"""Workflow history, selection, enqueue and export decision HTTP ownership."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from flask import Request, Response
from sqlalchemy.orm import Session

from pandrator.logic.dubbing.languages import TranslationLanguageConflict

from ..access.contracts import AccessContext, ProjectAction
from ..access.session_policy import require_session_access
from ..accounts.execution_actor import execution_actor_scope
from ..db.database import Database
from ..db.models import Job
from ..http.change_feed import note_changed_session
from ..http.domain_blueprints import DomainBlueprints
from ..http.schemas import StageSelectionUpdate
from ..plans.speech_plan_state import PreparationSettingsChanged
from ..providers.installed_speech_model import SpeechVoiceNotChosen
from ..sessions.sessions import SessionService
from ..settings.workflow_stage_types import stage_key_from_input
from ..subtitles.subtitle_selection import SubtitleSelectionUnavailable
from .voice_confirmation import VoiceNotConfirmed
from .workflow_handlers import WorkflowHandlers
from .workflow_resolution import stage_requested_sections
from .workflows import StageAlreadyRunning, WorkflowService

RouteResponse = Response | tuple[Response, int]


def workflow_summary(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep status and history, excluding artifact bodies before HTTP encoding."""

    def artifact_summary(item: Any) -> Any:
        if not isinstance(item, dict):
            return item
        return {
            key: value
            for key, value in item.items()
            if key not in {"metadata_json", "metadata", "path", "relative_path"}
        }

    return {
        **payload,
        "stages": [
            {
                **stage,
                "artifact": artifact_summary(stage.get("artifact")),
                "artifacts": [artifact_summary(item) for item in stage.get("artifacts", [])],
            }
            for stage in payload.get("stages", [])
        ],
    }


class ErrorResponder(Protocol):
    def __call__(
        self,
        code: str,
        message: str,
        status: int,
        details: Any = None,
    ) -> RouteResponse: ...


class StageHistoryReader(Protocol):
    def __call__(
        self,
        session: Session,
        session_id: str,
        stage_key: str,
        *,
        limit: int = 50,
        before_version: int | None = None,
    ) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class WorkflowRouteContext:
    database: Database
    sessions: SessionService
    workflows: WorkflowService
    workflow_handlers: WorkflowHandlers
    require_scope: Callable[..., Callable[[Callable[..., Any]], Callable[..., Any]]]
    error_response: ErrorResponder
    inline_credential_error: Callable[[dict[str, Any]], RouteResponse | None]
    connection_scope_error: Callable[..., RouteResponse | None]
    jsonify: Callable[[Any], Response]
    request: Callable[[], Request]
    stage_history: StageHistoryReader
    trash_stage_artifact: Callable[[Session, str, str, str], dict[str, Any]]
    rerun_impact: Callable[[Session, str, str], dict[str, Any]]
    # Segments the text, so it takes longer and is asked for on its own.
    audio_impact: Callable[[str, str], dict[str, Any] | None]
    choose_artifact: Callable[[Session, str, str, str], dict[str, Any]]
    clear_selection: Callable[[Session, str, str], dict[str, Any]]
    selection_update_type: Callable[[], type[StageSelectionUpdate]]
    job_payload: Callable[[Job], dict[str, Any]]
    access_context: Callable[[], AccessContext]


def register_workflow_session_routes(
    app: DomainBlueprints,
    context: WorkflowRouteContext,
) -> None:
    database = context.database
    workflows = context.workflows
    workflow_handlers = context.workflow_handlers
    require_scope = context.require_scope
    error_response = context.error_response
    inline_credential_error = context.inline_credential_error

    @app.get("/api/v1/sessions/<session_id>/workflow")
    @require_scope("app.read")
    def workflow_get(session_id: str):
        try:
            view = context.request().args.get("view", "full")
            if view not in {"full", "summary"}:
                return error_response("validation_error", "Unknown workflow view.", 422)
            snapshot = workflows.snapshot(session_id, access_context=context.access_context())
            return context.jsonify(workflow_summary(snapshot) if view == "summary" else snapshot)
        except KeyError:
            return error_response("not_found", "Project not found.", 404)

    @app.get("/api/v1/sessions/<session_id>/stages/<stage_key>/artifacts")
    @require_scope("app.read")
    def workflow_stage_artifacts(session_id: str, stage_key: str):
        stage_key = stage_key_from_input(stage_key)
        try:
            with database.snapshot_session() as db_session:
                require_session_access(db_session, context.access_context(), session_id)
                return context.jsonify(
                    context.stage_history(
                        db_session,
                        session_id,
                        stage_key,
                        limit=context.request().args.get("limit", 50, type=int),
                        before_version=context.request().args.get(
                            "before_version",
                            type=int,
                        ),
                    )
                )
        except KeyError:
            return error_response("not_found", "Project not found.", 404)
        except ValueError as error:
            return error_response("stage_unavailable", str(error), 409)

    @app.delete("/api/v1/sessions/<session_id>/stages/<stage_key>/artifacts/<artifact_id>")
    @require_scope("app.write")
    def workflow_stage_artifact_delete(
        session_id: str,
        stage_key: str,
        artifact_id: str,
    ):
        stage_key = stage_key_from_input(stage_key)
        try:
            with database.immediate_session() as db_session:
                require_session_access(
                    db_session, context.access_context(), session_id, ProjectAction.TRASH
                )
                return context.jsonify(
                    context.trash_stage_artifact(
                        db_session,
                        session_id,
                        stage_key,
                        artifact_id,
                    )
                )
        except KeyError:
            return error_response("not_found", "Project or artifact not found.", 404)
        except ValueError as error:
            return error_response("artifact_in_use", str(error), 409)

    @app.get("/api/v1/sessions/<session_id>/stages/<stage_key>/impact")
    @require_scope("app.read")
    def workflow_stage_impact(session_id: str, stage_key: str):
        stage_key = stage_key_from_input(stage_key)
        count_audio = context.request().args.get("audio") == "1"
        # The count does a run's work on the text, so it asks for a run's access.
        action = ProjectAction.RUN if count_audio else ProjectAction.READ
        try:
            with database.snapshot_session() as db_session:
                require_session_access(db_session, context.access_context(), session_id, action)
                impact = context.rerun_impact(db_session, session_id, stage_key)
        except KeyError:
            return error_response("not_found", "Project not found.", 404)
        except ValueError as error:
            return error_response("stage_unavailable", str(error), 409)
        if count_audio:
            # Outside the snapshot, which would stay open while a book is cut.
            with execution_actor_scope(context.access_context().actor):
                audio_impact = context.audio_impact(session_id, stage_key)
            if audio_impact is not None:
                impact = {**impact, "audio_impact": audio_impact}
        return context.jsonify(impact)

    @app.get("/api/v1/sessions/<session_id>/stages/<stage_key>/settings-mismatches")
    @require_scope("app.read")
    def workflow_stage_settings_mismatches(session_id: str, stage_key: str):
        stage_key = stage_key_from_input(stage_key)
        try:
            with database.snapshot_session() as db_session:
                require_session_access(db_session, context.access_context(), session_id)
                return context.jsonify(
                    {"mismatches": workflow_handlers.settings_mismatches(session_id, stage_key)}
                )
        except KeyError:
            return error_response("not_found", "Project not found.", 404)

    @app.put("/api/v1/sessions/<session_id>/stages/<stage_key>/selection")
    @require_scope("app.write")
    def workflow_stage_selection(session_id: str, stage_key: str):
        stage_key = stage_key_from_input(stage_key)
        payload = context.selection_update_type().model_validate(
            context.request().get_json(silent=True) or {}
        )
        raw_etag = context.request().headers.get("If-Match", "").strip('W/" ')
        try:
            expected = int(raw_etag)
        except ValueError:
            return error_response(
                "precondition_required",
                "If-Match must contain the current selection revision.",
                428,
            )
        try:
            with database.immediate_session() as db_session:
                require_session_access(
                    db_session, context.access_context(), session_id, ProjectAction.EDIT
                )
                history = context.stage_history(db_session, session_id, stage_key)
                if int(history["revision"]) != expected:
                    return error_response(
                        "revision_conflict",
                        "The selected stage artifact changed in another client.",
                        409,
                    )
                if payload.artifact_id:
                    result = context.choose_artifact(
                        db_session, session_id, stage_key, payload.artifact_id
                    )
                else:
                    result = context.clear_selection(db_session, session_id, stage_key)
            return context.jsonify(result)
        except KeyError:
            return error_response("not_found", "Project or artifact not found.", 404)
        except ValueError as error:
            return error_response("validation_error", str(error), 422)

    @app.post("/api/v1/sessions/<session_id>/stages/<stage_key>/run")
    @require_scope("app.run")
    def workflow_run_stage(session_id: str, stage_key: str):
        stage_key = stage_key_from_input(stage_key)
        try:
            with database.snapshot_session() as db_session:
                require_session_access(
                    db_session, context.access_context(), session_id, ProjectAction.RUN
                )
        except KeyError:
            return error_response("not_found", "Project not found.", 404)
        settings = context.request().get_json(silent=True) or {}
        if not isinstance(settings, dict):
            return error_response("validation_error", "Stage settings must be an object.", 422)
        if rejected := inline_credential_error(settings):
            return rejected
        if rejected := context.connection_scope_error(
            settings,
            where="stage_run",
            workspace_id=None,
            session_id=session_id,
            flat_sections=tuple(stage_requested_sections(stage_key)),
        ):
            return rejected
        ask_about_voice = settings.pop("ask_about_voice", False) is True
        try:
            job = workflows.run_stage_for_user(
                context.access_context(),
                session_id,
                stage_key,
                settings,
                ask_about_voice=ask_about_voice,
            )
        except KeyError:
            return error_response("not_found", "Project not found.", 404)
        except SubtitleSelectionUnavailable as error:
            return error_response(error.code, str(error), 409)
        except StageAlreadyRunning as error:
            return error_response(
                error.code,
                str(error),
                409,
                {"job_id": error.job_id, "stage_key": error.stage_key},
            )
        except SpeechVoiceNotChosen as error:
            return error_response(error.code, str(error), 409, error.details)
        except (PreparationSettingsChanged, VoiceNotConfirmed) as error:
            return error_response(error.code, str(error), 409, error.details)
        except TranslationLanguageConflict as error:
            return error_response("validation_error", str(error), 422)
        except ValueError as error:
            return error_response("stage_unavailable", str(error), 409)
        return context.jsonify(context.job_payload(job)), 202


def register_workflow_job_routes(
    app: DomainBlueprints,
    context: WorkflowRouteContext,
) -> None:
    workflows = context.workflows
    require_scope = context.require_scope
    error_response = context.error_response

    @app.post("/api/v1/jobs/<job_id>/video-tail-decision")
    @require_scope("app.run")
    def job_video_tail_decision(job_id: str):
        body = context.request().get_json(silent=True)
        if not isinstance(body, dict) or body.get("action") not in ("stop", "extend"):
            return error_response("validation_error", "Choose stop or extend.", 422)
        try:
            job = workflows.decide_video_tail_for_user(
                context.access_context(), job_id, body["action"]
            )
        except KeyError:
            return error_response("not_found", "Job not found.", 404)
        except ValueError as error:
            return error_response("export_conflict", str(error), 409)
        note_changed_session(job.session_id)
        return context.jsonify(context.job_payload(job)), 200 if body["action"] == "stop" else 202
