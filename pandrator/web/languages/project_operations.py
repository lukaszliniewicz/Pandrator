"""Durable selected-language previews composed from existing workflow authorities."""

from __future__ import annotations

import hmac
import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from threading import Event, Thread

from sqlalchemy import select

from pandrator.logic.dubbing.languages import TranslationLanguageConflict

from ..access.contracts import AccessContext, AccessDenied, ProjectAction, ProjectNotFound
from ..access.translation_project_policy import require_translation_project_access
from ..accounts.auth import Principal
from ..accounts.execution_actor import UserActor, actor_from_principal, execution_actor_scope
from ..artifacts.artifacts import sha256_file
from ..db import models as m
from ..dispatch.dispatch import TERMINAL_DISPATCH_RUN_STATUSES
from ..http.idempotency import IdempotencyConflict
from ..jobs.generation_scheduling import generation_resource_keys
from ..jobs.review_holds import (
    ReviewHoldActive,
    hold_overrides_cover,
    live_holds_for_branch,
    record_hold_override,
)
from ..plans.speech_plan_context import plan_signature, signature_matches
from ..plans.speech_plan_workspace import selected_text, speech_plan_status
from ..settings.settings_policy import RevisionConflict, stable_hash
from ..subtitles.subtitle_attribution import attribution_from_principal
from ..workflow.workflow_plans import WorkflowPlanError
from .multilingual_setup import canonical_language
from .translation_projects import (
    selected_translation_artifact,
    selected_translation_payload,
)
from .translation_refresh import (
    REFRESH_OUTPUTS,
    capture_refresh_settings,
    public_speech_plan,
    refresh_estimate,
    refresh_makes_speech,
    refresh_selection_view,
    refresh_settings_fingerprint,
    refresh_video_tail_state,
    speech_plan_state,
    video_tail_decision_message,
)


class ProjectOperationError(RevisionConflict):
    def __init__(
        self, code: str, message: str, status_code: int = 409, *, details: dict | None = None
    ):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.details = details or {}


class OperationCancelled(ProjectOperationError):
    def __init__(self):
        super().__init__("operation_canceled", "The project operation was canceled.")


# A finished or terminated dispatch run no longer owns a partial translation.
# A failed run stays resumable and must still be answered before a new one.
_DISPATCH_RUNS_NOT_RESUMED = tuple(sorted(TERMINAL_DISPATCH_RUN_STATUSES - {"failed"}))


# An execute goes through its languages one after the other and notes each one.
# After this long without a note nobody is working on the rest any more.
_SUBMISSION_SILENCE = timedelta(minutes=10)
_HEARTBEAT_SECONDS = 60.0
logger = logging.getLogger(__name__)
_NOT_SUBMITTED = "Pandrator did not get to this language. Try it again with a new preview."


def _translation_moved(db, artifact) -> ProjectOperationError:
    return ProjectOperationError(
        "translation_moved",
        "The language has another translation by now than the one named. Look at the new one and "
        "make a new preview with its ID.",
        409,
        details={"selected_translation": selected_translation_payload(db, artifact)},
    )


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _key(operation_id: str, branch_id: str, attempt: int) -> str:
    return f"{operation_id}:{branch_id}:{attempt}"


class TranslationProjectOperationService:
    def __init__(self, services):
        self.services = services
        self.database = services.database

    @staticmethod
    def _context(principal):
        try:
            actor = actor_from_principal(principal)
        except (TypeError, ValueError):
            raise AccessDenied() from None
        if type(actor) is not UserActor:
            raise AccessDenied()
        return AccessContext(actor)

    def _authorize(self, db, project_id, principal, action=ProjectAction.READ, *, write=False):
        context = self._context(principal)
        access = require_translation_project_access(db, context, project_id, action)
        if write and "app.write" not in context.actor.scopes:
            raise AccessDenied()
        return access

    def _owned(
        self,
        db,
        operation_id,
        principal,
        target_identity,
        action=ProjectAction.READ,
        *,
        write=False,
    ):
        self._context(principal)
        row = db.execute(
            select(
                m.TranslationProjectOperation.project_id,
                m.TranslationProjectOperation.principal_subject,
                m.TranslationProjectOperation.target_instance_id,
            ).where(m.TranslationProjectOperation.id == operation_id)
        ).one_or_none()
        if row is None or row.principal_subject != principal.subject:
            raise ProjectOperationError("not_found", "Project operation not found.", 404)
        self._authorize(db, row.project_id, principal, action, write=write)
        if row.target_instance_id != str(target_identity.get("instance_id") or ""):
            raise ProjectOperationError(
                "target_identity_mismatch", "The operation belongs to another instance."
            )
        return db.get(m.TranslationProjectOperation, operation_id)

    def _branch_guard(self, db, project_id: str, branch_id: str) -> dict:
        branch = db.get(m.TranslationProjectBranch, branch_id)
        if branch is None or branch.project_id != project_id:
            raise ProjectOperationError(
                "branch_not_owned", "A selected branch does not belong to this project.", 422
            )
        record = db.get(m.SessionRecord, branch.session_id)
        if record is None or record.trashed_at is not None:
            raise RevisionConflict("The language session is unavailable or trashed.")
        checkpoint = db.get(m.Artifact, branch.source_checkpoint_artifact_id)
        if (
            checkpoint is None
            or checkpoint.session_id != branch.session_id
            or not branch.source_content_hash
            or checkpoint.content_hash != branch.source_content_hash
        ):
            raise RevisionConflict("The pinned branch checkpoint is missing or changed.")
        try:
            path = self.services.paths.managed_path(checkpoint.relative_path)
            valid = path.is_file() and sha256_file(path) == branch.source_content_hash
        except (OSError, ValueError):
            valid = False
        if not valid:
            raise RevisionConflict("The pinned branch checkpoint file is missing or changed.")
        settings, _ = self.services.workspace_settings.resolve_in_session(
            db,
            branch.session_id,
            sections=["translation"],
        )
        target = canonical_language(str(settings["translation"].get("target_language") or ""))
        if target != canonical_language(branch.target_language):
            raise RevisionConflict(
                "The effective translation language differs from the branch's fixed language."
            )
        return {
            "branch_id": branch.id,
            "session_id": branch.session_id,
            "target_language": branch.target_language,
            "checkpoint_artifact_id": branch.source_checkpoint_artifact_id,
            "checkpoint_content_hash": branch.source_content_hash,
        }

    @staticmethod
    def _partial_dispatch(db, session_id):
        return db.scalar(
            select(m.DispatchRun)
            .where(
                m.DispatchRun.session_id == session_id,
                m.DispatchRun.kind == "translation",
                m.DispatchRun.status.not_in(_DISPATCH_RUNS_NOT_RESUMED),
                (m.DispatchRun.completed_batch_count > 0)
                | m.DispatchRun.status.in_(("ready", "running", "finalizing")),
            )
            .order_by(m.DispatchRun.created_at.desc())
            .limit(1)
        )

    def _generation_capture(self, project_id, principal, branch, *, mode="missing"):
        with self.database.session() as db:
            self._authorize(db, project_id, principal, ProjectAction.RUN)
        status = speech_plan_status(self.services, branch["session_id"], summary=True)
        revision_id = status["selected_revision_id"]
        active = next((row for row in status["items"] if row["id"] == revision_id), None)
        if not status["can_generate"] or not active or not active["reviewed"]:
            raise RevisionConflict(
                status.get("generation_blocked_reason")
                or status.get("warning")
                or "Review the current matching speech plan before generation."
            )
        with self.database.session() as db:
            self._authorize(db, project_id, principal, ProjectAction.RUN)
            revision = db.get(m.GenerationPlanRevision, revision_id)
            source = status.get("current_input") or {}
            source_artifact = db.get(m.Artifact, str(source.get("artifact_id") or ""))
            source = {
                **source,
                "content_hash": source_artifact.content_hash if source_artifact else None,
            }
            frozen = revision.settings_json or {}
            from ..plans.speech_plan_source import (
                TIMING_ONLY_WARNING,
                revision_source_compatibility,
            )

            compatibility = revision_source_compatibility(db, frozen, source_artifact)
            if (
                not source.get("artifact_id")
                or not source.get("content_hash")
                or not frozen.get("_source_artifact_id")
                or compatibility == "incompatible"
            ):
                raise RevisionConflict(
                    "The reviewed speech plan does not match the current input ID and hash."
                )
            review = db.get(m.SpeechPlanReview, revision_id)
            if review is None or not signature_matches(
                db, revision_id, review.content_hash, live=status["content_signature"]
            ):
                raise RevisionConflict(
                    "The current speech-plan review no longer matches its content."
                )
        sid = branch["session_id"]
        stale_only = mode == "missing"
        selection = self.services.generation.preview_selection(
            sid,
            speech_plan_revision_id=revision_id,
            stale_only=stale_only,
        )
        blocks_total = int(selection["total_count"])
        blocks_to_generate = int(selection["generate_count"])
        selection_hash = selection["selection_hash"]
        guard_fields = (
            "snapshot_input_hash",
            "snapshot_guard",
            "snapshot_source_run_id",
            "speech_plan_revision_id",
            "settings_source_identity",
        )
        generation_guard = {
            "mode": mode,
            "selection_hash": selection_hash,
            "blocks_total": blocks_total,
            "blocks_to_generate": blocks_to_generate,
            "revision_id": revision_id,
            "content_signature": status["content_signature"],
            "current_input": {key: source[key] for key in ("artifact_id", "content_hash")},
            "source_compatibility": compatibility,
            "warnings": [TIMING_ONLY_WARNING] if compatibility == "timing_only" else [],
        }
        if stale_only and blocks_to_generate == 0:
            return None, generation_guard
        prepared = self.services.generation.prepare_start(
            sid,
            speech_plan_revision_id=revision_id,
            stale_only=stale_only,
            expected_selection_hash=selection_hash if stale_only else None,
            retain_speech_inputs=False,
        )
        generation_guard.update({key: prepared.get(key) for key in guard_fields})
        generation_guard["resolved_settings_hash"] = stable_hash(prepared["resolved_for_new"][0])
        return prepared, generation_guard

    def _refresh_preflight(
        self,
        project_id,
        selected_branch_ids,
        expected_translation_artifact_ids,
        override_hold_ids,
        override_note,
        principal,
    ):
        """Refuse a refresh preview in the contract's order, before any capture."""
        with execution_actor_scope(self._context(principal).actor):
            with self.database.session() as db:
                self._authorize(db, project_id, principal, ProjectAction.RUN)
                branches = {}
                for branch_id in selected_branch_ids:
                    branch = db.get(m.TranslationProjectBranch, branch_id)
                    if branch is None or branch.project_id != project_id:
                        raise ProjectOperationError(
                            "branch_not_owned",
                            "A selected branch does not belong to this project.",
                            422,
                        )
                    branches[branch_id] = branch
                selected = {}
                for branch_id in selected_branch_ids:
                    artifact = selected_translation_artifact(db, branches[branch_id])
                    expected = expected_translation_artifact_ids[branch_id]
                    if artifact is None or artifact.id != expected:
                        raise _translation_moved(db, artifact)
                    selected[branch_id] = artifact
                for branch_id in selected_branch_ids:
                    holds = live_holds_for_branch(db, branch_id)
                    if not hold_overrides_cover(holds, override_hold_ids, override_note):
                        labels = "; ".join(str(hold.get("label") or "") for hold in holds)
                        raise ProjectOperationError(
                            "review_hold_active",
                            f"A review hold is active on this branch: {labels}.",
                            409,
                            details={"holds": holds},
                        )
                for branch_id in selected_branch_ids:
                    branch = branches[branch_id]
                    state = speech_plan_state(db, branch.session_id, selected[branch_id])
                    if not state["reviewed"] or not state["matches"]:
                        raise ProjectOperationError(
                            "speech_plan_review_required",
                            "Review the current matching speech plan before refreshing outputs.",
                            409,
                            details={"speech_plan": public_speech_plan(state)},
                        )

    def _resolved_video_artifact(self, db, session_id):
        from ..artifacts.source_resolution import resolve_media_source

        media_resolution = resolve_media_source(db, session_id)
        artifact = media_resolution.artifact
        if artifact is None or not media_resolution.has_video:
            raise ProjectOperationError(
                "video_target_required",
                "A dub_video refresh requires a video media target.",
                409,
            )
        return artifact

    def _video_target_identity(self, db, session_id):
        """Identify the current media target without probing it."""
        artifact = self._resolved_video_artifact(db, session_id)
        return {"artifact_id": artifact.id, "content_hash": artifact.content_hash}

    def _require_video_target(self, db, session_id):
        from .translation_refresh import video_target_receipt

        artifact = self._resolved_video_artifact(db, session_id)
        receipt = video_target_receipt(self.services.paths, artifact)
        if receipt is None:
            raise ProjectOperationError(
                "video_target_required",
                "A dub_video refresh requires a video media target with a video stream.",
                409,
            )
        return receipt

    def _refresh_execute_guard(
        self, db, branch_id, session_id, refresh_capture, *, probed_video_target=None
    ):
        branch = db.get(m.TranslationProjectBranch, branch_id)
        if branch is None or branch.session_id != session_id:
            raise RevisionConflict("The branch for this refresh is no longer available.")
        artifact = selected_translation_artifact(db, branch)
        if artifact is None or artifact.id != refresh_capture["translation_artifact_id"]:
            raise _translation_moved(db, artifact)
        holds = live_holds_for_branch(db, branch_id)
        if not hold_overrides_cover(
            holds,
            refresh_capture.get("override_hold_ids"),
            refresh_capture.get("override_note"),
        ):
            raise ReviewHoldActive(holds)
        state = speech_plan_state(db, session_id, artifact)
        if (
            state["revision_id"] != refresh_capture["speech_plan_revision_id"]
            or state["content_signature"] != refresh_capture["speech_plan_signature"]
            or not state["reviewed"]
            or not state["matches"]
        ):
            raise ProjectOperationError(
                "speech_plan_review_required",
                "Review the current matching speech plan before refreshing outputs.",
                409,
                details={"speech_plan": public_speech_plan(state)},
            )
        if "dub_video" in list(refresh_capture.get("outputs") or []):
            # The ffprobe ran before this writer transaction opened; under
            # the lock only the target identity is resolved and compared.
            current_target = self._video_target_identity(db, session_id)
            expected_target = refresh_capture.get("video_target")
            if (
                isinstance(expected_target, dict)
                and expected_target
                and current_target != expected_target
            ):
                raise ProjectOperationError(
                    "video_target_changed",
                    "The video media target changed after preview.",
                    409,
                )
            if probed_video_target is not None and current_target != probed_video_target:
                raise ProjectOperationError(
                    "video_target_changed",
                    "The video media target changed after preview.",
                    409,
                )
        return artifact, state

    @staticmethod
    def _refresh_resource_keys(session_id, snapshot, outputs) -> list[str]:
        """Subtitles alone need the project, and not the speech service it uses."""
        if refresh_makes_speech(outputs):
            return generation_resource_keys(session_id, snapshot)
        return [f"session:{session_id}"]

    def _refresh_capture(
        self,
        project_id,
        branch_id,
        refresh_request,
        principal,
    ):
        with execution_actor_scope(self._context(principal).actor):
            with self.database.session() as db:
                self._authorize(db, project_id, principal, ProjectAction.RUN)
                branch = db.get(m.TranslationProjectBranch, branch_id)
                if branch is None or branch.project_id != project_id:
                    raise ProjectOperationError(
                        "branch_not_owned",
                        "A selected branch does not belong to this project.",
                        422,
                    )
                guard = self._branch_guard(db, project_id, branch_id)
                artifact = selected_translation_artifact(db, branch)
                if (
                    artifact is None
                    or artifact.id
                    != refresh_request["expected_translation_artifact_ids"][branch_id]
                ):
                    raise _translation_moved(db, artifact)
                holds = live_holds_for_branch(db, branch_id)
                if not hold_overrides_cover(
                    holds,
                    refresh_request["override_hold_ids"],
                    refresh_request["override_note"],
                ):
                    labels = "; ".join(str(hold.get("label") or "") for hold in holds)
                    raise ProjectOperationError(
                        "review_hold_active",
                        f"A review hold is active on this branch: {labels}.",
                        409,
                        details={"holds": holds},
                    )
                state = speech_plan_state(db, guard["session_id"], artifact)
                if not state["reviewed"] or not state["matches"]:
                    raise ProjectOperationError(
                        "speech_plan_review_required",
                        "Review the current matching speech plan before refreshing outputs.",
                        409,
                        details={"speech_plan": public_speech_plan(state)},
                    )
                video_target = None
                if "dub_video" in refresh_request["outputs"]:
                    video_target = self._require_video_target(db, guard["session_id"])
                selected_id = artifact.id
                selected_hash = artifact.content_hash
                from ..subtitles.export_contract import normalize_audio_mode

                with self.database.snapshot_session() as settings_db:
                    resolved_settings, settings_fingerprint = capture_refresh_settings(
                        self.services.workspace_settings,
                        settings_db,
                        guard["session_id"],
                    )
                    output_settings = self.services.workspace_settings.get_in_session(
                        settings_db, guard["session_id"], "output"
                    )["effective"]
                try:
                    configured_audio_mode = normalize_audio_mode(output_settings.get("audio_mode"))
                except ValueError:
                    configured_audio_mode = "dubbing_only"
                audio_mode = (
                    configured_audio_mode
                    if configured_audio_mode in {"dubbing_only", "mixed"}
                    else "dubbing_only"
                )
            selection = refresh_selection_view(
                self.services,
                guard["session_id"],
                state["revision_id"],
                resolved_snapshot=resolved_settings,
            )
            blocks_total = int(selection.get("total_count") or 0)
            makes_speech = refresh_makes_speech(refresh_request["outputs"])
            blocks_to_generate = int(selection.get("generate_count") or 0) if makes_speech else 0
            estimate = refresh_estimate(
                self.services,
                guard["session_id"],
                blocks_to_generate,
                resolved_snapshot=resolved_settings,
            )
            tail_state = refresh_video_tail_state(
                self.services,
                guard["session_id"],
                state["revision_id"],
                list(refresh_request["outputs"]),
                resolved_snapshot=resolved_settings,
                selection=selection,
            )
            if tail_state is not None:
                raise ProjectOperationError(
                    "video_tail_decision_required",
                    video_tail_decision_message(tail_state),
                    409,
                    details=tail_state,
                )
            from ..workflow.plan_disclosures import is_external, speech_service

            resource_locks = self._refresh_resource_keys(
                guard["session_id"], resolved_settings, refresh_request["outputs"]
            )
            selected_providers = (
                [speech_service(resolved_settings.get("tts") or {})] if makes_speech else []
            )
            external_services = [item for item in selected_providers if is_external(item)]
            required_confirmations = (
                ["external_provider", "estimated_cost_unknown"]
                if blocks_to_generate > 0 and external_services
                else []
            )
            public = {
                "blocks_total": blocks_total,
                "blocks_to_generate": blocks_to_generate,
                "estimate": estimate,
                "speech_plan": public_speech_plan(state),
                "warnings": list(state.get("warnings") or []),
                "outputs": list(refresh_request["outputs"]),
                "audio_mode": audio_mode,
                "selected_providers": selected_providers,
                "external_services": external_services,
                "resource_locks": resource_locks,
                "input": {
                    "artifact_id": selected_id,
                    "content_hash": selected_hash,
                },
                "required_confirmations": required_confirmations,
            }
            capture = {
                "guard": guard,
                "refresh": {
                    "translation_artifact_id": selected_id,
                    "speech_plan_revision_id": state["revision_id"],
                    "speech_plan_signature": state["content_signature"],
                    "selection_hash": selection["selection_hash"],
                    "settings_fingerprint": settings_fingerprint,
                    "video_target": video_target,
                    "outputs": list(refresh_request["outputs"]),
                    "audio_mode": audio_mode,
                    "override_hold_ids": list(refresh_request["override_hold_ids"]),
                    "override_note": refresh_request["override_note"],
                },
                "public": public,
            }
            return capture

    def _capture(
        self,
        project_id,
        branch_id,
        action,
        export_kind,
        principal,
        target_identity,
        refresh_request=None,
        mode="missing",
    ):
        if action == "refresh_outputs" and refresh_request is not None:
            return self._refresh_capture(
                project_id,
                branch_id,
                refresh_request,
                principal,
            )
        with execution_actor_scope(self._context(principal).actor):
            with self.database.session() as db:
                self._authorize(db, project_id, principal, ProjectAction.RUN)
                guard = self._branch_guard(db, project_id, branch_id)
                if action in {"generate", "translate"} or (
                    action == "export" and export_kind != "subtitles"
                ):
                    holds = live_holds_for_branch(db, branch_id)
                    if holds:
                        labels = "; ".join(str(hold.get("label") or "") for hold in holds)
                        raise ProjectOperationError(
                            "review_hold_active",
                            f"A review hold is active on this branch: {labels}.",
                            409,
                            details={"holds": holds},
                        )
                dispatch = (
                    self._partial_dispatch(db, guard["session_id"])
                    if action == "translate"
                    else None
                )
                if dispatch:
                    raise ProjectOperationError(
                        "manual_resume_required",
                        "Resume the existing translation dispatch authority.",
                        details={"dispatch_run_id": dispatch.id, "manual_resume_required": True},
                    )
            capture = {"guard": guard}
            if action == "generate":
                prepared, generation_guard = self._generation_capture(
                    project_id, principal, guard, mode=mode
                )
                capture["generation_guard"] = generation_guard
                public = {
                    "mode": mode,
                    "blocks_total": generation_guard["blocks_total"],
                    "blocks_to_generate": generation_guard["blocks_to_generate"],
                    "speech_plan_revision_id": generation_guard["revision_id"],
                    "input": generation_guard["current_input"],
                    "source_compatibility": generation_guard["source_compatibility"],
                    "warnings": generation_guard["warnings"],
                    "language_preflight": {},
                    "required_confirmations": [],
                }
                if prepared is None:
                    capture["public"] = public
                    return capture
                snapshot = prepared["frozen_snapshot"]
                public["language_preflight"] = snapshot.get("tts_language_snapshot", {})
                from ..workflow.plan_disclosures import is_external, speech_service

                disclosures = [speech_service(snapshot.get("tts") or {})]
                external = [item for item in disclosures if is_external(item)]
                public.update(
                    selected_providers=disclosures,
                    external_services=external,
                    resource_locks=generation_resource_keys(guard["session_id"], snapshot),
                )
                if external:
                    public["required_confirmations"] = [
                        "external_provider",
                        "estimated_cost_unknown",
                    ]
            else:
                overrides = (
                    {"source_artifact_id": guard["checkpoint_artifact_id"]}
                    if action == "translate"
                    else {}
                )
                if action == "export" and export_kind == "subtitles":
                    overrides.update(
                        export_mode="subtitles",
                        subtitle_mode="translation",
                        subtitle_format="srt",
                        subtitle_selection="translation",
                    )
                public = self.services.workflow_plans.create(
                    principal=principal,
                    target_identity=target_identity,
                    session_id=guard["session_id"],
                    target_stage=action,
                    overrides=overrides,
                    continuation=False,
                )
                capture["plan"] = public
            capture["public"] = public
            return capture

    def preview(
        self,
        project_id: str,
        selected_branch_ids: list[str],
        *,
        expected_project_revision: int,
        action: str,
        principal: Principal,
        target_identity: dict,
        idempotency_key: object,
        export_kind: str = "configured",
        expected_translation_artifact_ids: dict[str, str] | None = None,
        outputs: list[str] | None = None,
        override_hold_ids: list[str] | None = None,
        override_note: str = "",
        mode: str = "missing",
        _retry_from: dict | None = None,
    ) -> dict:
        if action not in {
            "translate",
            "generate",
            "export",
            "refresh_outputs",
        } or export_kind not in {
            "configured",
            "subtitles",
        }:
            raise ValueError(
                "Choose translate, generate, export or refresh_outputs and a supported export kind."
            )
        if mode not in {"missing", "all"}:
            raise ValueError("Choose 'missing' or 'all' for the generation mode.")
        if mode != "missing" and action != "generate":
            raise ValueError("Only generate accepts an explicit 'all' mode.")
        if not 1 <= len(selected_branch_ids) <= 20 or len(set(selected_branch_ids)) != len(
            selected_branch_ids
        ):
            raise ValueError("Select between 1 and 20 unique language branches.")
        override_ids = list(dict.fromkeys(override_hold_ids or []))
        note = str(override_note or "")
        refresh_request = None
        if action == "refresh_outputs":
            if (
                not isinstance(expected_translation_artifact_ids, dict)
                or set(expected_translation_artifact_ids) != set(selected_branch_ids)
                or any(
                    not isinstance(value, str) or not value.strip()
                    for value in expected_translation_artifact_ids.values()
                )
            ):
                raise ValueError(
                    "Name one expected translation artifact for every selected branch."
                )
            if (
                not isinstance(outputs, list)
                or not 1 <= len(outputs) <= len(REFRESH_OUTPUTS)
                or len(set(outputs)) != len(outputs)
                or any(value not in REFRESH_OUTPUTS for value in outputs)
            ):
                raise ValueError(
                    "Choose one or more unique refresh outputs from dub_audio, dub_video and subtitles."
                )
            refresh_request = {
                "expected_translation_artifact_ids": dict(expected_translation_artifact_ids),
                "outputs": list(outputs),
                "override_hold_ids": override_ids,
                "override_note": note,
            }
        elif (
            expected_translation_artifact_ids is not None
            or outputs is not None
            or override_ids
            or note
        ):
            raise ValueError(
                "Only refresh_outputs accepts expected translations, outputs and hold overrides."
            )
        key = self.services.idempotency.validate_key(idempotency_key)
        request_payload = {
            "project_id": project_id,
            "branch_ids": selected_branch_ids,
            "revision": expected_project_revision,
            "action": action,
            "export_kind": export_kind,
            "mode": mode if action == "generate" else "missing",
            "retry_from": (_retry_from or {}).get("id"),
            "target": target_identity,
        }
        if refresh_request is not None:
            request_payload["refresh"] = refresh_request
        with self.database.session() as db:
            self._authorize(db, project_id, principal, ProjectAction.RUN)
            request_digest = self.services.idempotency.request_digest(
                "previewProjectOperation", request_payload
            )
            receipt = db.scalar(
                select(m.ApiIdempotency).where(
                    m.ApiIdempotency.principal_subject == principal.subject,
                    m.ApiIdempotency.operation_id == "previewProjectOperation",
                    m.ApiIdempotency.idempotency_key == key,
                )
            )
            if receipt and _aware(receipt.expires_at) > m.utcnow():
                if receipt.request_digest != request_digest:
                    raise IdempotencyConflict("This preview key was used with different arguments.")
                if receipt.state == "completed":
                    return self.get(
                        receipt.response_json["id"],
                        principal=principal,
                        target_identity=target_identity,
                    )
            project = db.get(m.TranslationProject, project_id)
            if project is None:
                raise KeyError(project_id)
            if project.revision != expected_project_revision:
                raise RevisionConflict("The translation project changed. Refresh the selection.")
            for branch_id in selected_branch_ids:
                branch = db.get(m.TranslationProjectBranch, branch_id)
                if branch is None or branch.project_id != project_id:
                    raise ProjectOperationError(
                        "branch_not_owned",
                        "A selected branch does not belong to this project.",
                        422,
                    )
            references = {
                branch_id: {
                    "branch_id": branch_id,
                    "session_id": db.get(m.TranslationProjectBranch, branch_id).session_id,
                    "target_language": db.get(
                        m.TranslationProjectBranch, branch_id
                    ).target_language,
                }
                for branch_id in selected_branch_ids
            }
        prior_children = {
            child["branch_id"]: child for child in (_retry_from or {}).get("children", [])
        }
        if refresh_request is not None:
            preflight_ids = [
                branch_id
                for branch_id in selected_branch_ids
                if not prior_children.get(branch_id)
                or prior_children[branch_id]["state"]
                in {"failed", "blocked", "canceled", "skipped"}
            ]
            if preflight_ids:
                self._refresh_preflight(
                    project_id,
                    preflight_ids,
                    refresh_request["expected_translation_artifact_ids"],
                    refresh_request["override_hold_ids"],
                    refresh_request["override_note"],
                    principal,
                )
        captures, children = {}, []
        for branch_id in selected_branch_ids:
            prior = prior_children.get(branch_id)
            child = {
                **references[branch_id],
                "attempt": int((prior or {}).get("attempt", 0)) + 1,
                "state": "pending",
                "eligible": True,
            }
            if prior and prior["state"] in {"completed", "existing"}:
                assert _retry_from is not None
                retained = prior
                while retained.get("state") == "existing" and isinstance(
                    retained.get("retained"), dict
                ):
                    retained = retained["retained"]
                retained_view = deepcopy(retained)
                retained_view.pop("preview", None)
                child.update(
                    state="existing",
                    eligible=False,
                    attempt=prior["attempt"],
                    retained=retained_view,
                    previous_operation_id=_retry_from["id"],
                )
            elif prior and prior["state"] not in {"failed", "blocked", "canceled", "skipped"}:
                child.update(
                    state="skipped",
                    eligible=False,
                    reason="This child is active or awaiting an agent; resume its existing authority.",
                )
                for key in ("dispatch_run_id", "run_id", "manual_resume_required"):
                    if key in prior:
                        child[key] = prior[key]
            else:
                try:
                    captures[branch_id] = self._capture(
                        project_id,
                        branch_id,
                        action,
                        export_kind,
                        principal,
                        target_identity,
                        refresh_request=refresh_request,
                        mode=mode,
                    )
                    if (
                        action == "generate"
                        and mode == "missing"
                        and captures[branch_id]["public"]["blocks_to_generate"] == 0
                    ):
                        child.update(
                            state="existing",
                            eligible=False,
                            reason="Every speech block already has a recording.",
                        )
                except (PermissionError, ProjectNotFound):
                    raise
                except TranslationLanguageConflict as error:
                    raise ProjectOperationError("validation_error", str(error), 422) from error
                except (RevisionConflict, WorkflowPlanError, ValueError, KeyError) as error:
                    if action == "refresh_outputs" and isinstance(error, ProjectOperationError):
                        raise
                    child.update(state="skipped", eligible=False, reason=str(error))
                    if isinstance(error, ProjectOperationError):
                        child.update(error.details)
            children.append(child)
        now = m.utcnow()
        private = {
            "capture_version": 2,
            "mode": mode if action == "generate" else "missing",
            "project_revision": expected_project_revision,
            "target": deepcopy(target_identity),
            "export_kind": export_kind,
            "captures": captures,
            "previous_operation_id": (_retry_from or {}).get("id"),
            "expires_at": (now + timedelta(minutes=30)).isoformat(),
        }
        if refresh_request is not None:
            private["refresh_request"] = deepcopy(refresh_request)
        operation_id = str(uuid.uuid4())
        with self.database.immediate_session() as db:
            self._authorize(db, project_id, principal, ProjectAction.RUN)
            project = db.get(m.TranslationProject, project_id)
            if project is None or project.revision != expected_project_revision:
                raise RevisionConflict("The project changed during preview.")
            reservation = self.services.idempotency.begin(
                db,
                principal=principal,
                operation_id="previewProjectOperation",
                idempotency_key=key,
                payload=request_payload,
            )
            if reservation.replayed:
                operation_id = reservation.response[0]["id"]
            else:
                self._prune_expired_previews(db)
                db.add(
                    m.TranslationProjectOperation(
                        id=operation_id,
                        project_id=project_id,
                        principal_subject=principal.subject,
                        target_instance_id=str(target_identity.get("instance_id") or ""),
                        action=action,
                        status="preview",
                        preview_digest=stable_hash(private),
                        preview_json=private,
                        children_json=children,
                        expires_at=now + timedelta(minutes=30),
                    )
                )
                self.services.idempotency.complete(
                    db,
                    reservation,
                    response={"id": operation_id},
                    status_code=201,
                    resource_kind="project_operation",
                    resource_id=operation_id,
                )
        return self.get(operation_id, principal=principal, target_identity=target_identity)

    def _prune_expired_previews(self, db) -> None:
        """Delete unused expired previews so their captures do not accumulate."""

        now = m.utcnow()
        expired = list(
            db.scalars(
                select(m.TranslationProjectOperation).where(
                    m.TranslationProjectOperation.status == "preview",
                    m.TranslationProjectOperation.expires_at <= now,
                )
            )
        )
        if not expired:
            return
        expired_ids = {operation.id for operation in expired}
        for receipt in db.scalars(
            select(m.ApiIdempotency).where(
                m.ApiIdempotency.operation_id == "previewProjectOperation",
                m.ApiIdempotency.state == "completed",
            )
        ):
            if (
                isinstance(receipt.response_json, dict)
                and receipt.response_json.get("id") in expired_ids
            ):
                db.delete(receipt)
        for operation in expired:
            db.delete(operation)

    def _validate_operation(
        self, db, operation, supplied_digest, target_identity, *, accepted=False
    ):
        """``accepted``: its start was admitted in time; how long it takes does not matter."""
        if int((operation.preview_json or {}).get("capture_version") or 0) < 2:
            raise ProjectOperationError("preview_digest_mismatch", "Make a new preview.")
        if not hmac.compare_digest(operation.preview_digest, str(supplied_digest or "")):
            raise ProjectOperationError(
                "preview_digest_mismatch", "The preview digest does not match."
            )
        if stable_hash(operation.preview_json) != operation.preview_digest:
            raise ProjectOperationError(
                "preview_invalid", "The stored preview failed its integrity check."
            )
        if not accepted and _aware(operation.expires_at) <= m.utcnow():
            raise ProjectOperationError(
                "preview_expired", "The preview expired; create a new preview."
            )
        target = operation.preview_json["target"]
        if any(
            target.get(key) != target_identity.get(key)
            for key in (
                "instance_id",
                "canonical_origin",
                "application_version",
            )
        ):
            raise ProjectOperationError("target_identity_mismatch", "The preview target changed.")
        project = db.get(m.TranslationProject, operation.project_id)
        if project is None or project.revision != operation.preview_json["project_revision"]:
            raise RevisionConflict("The project changed after preview.")

    def _enqueue_guard(self, db, operation_id, branch_id, principal, target_identity):
        operation = self._owned(db, operation_id, principal, target_identity, ProjectAction.RUN)
        if operation.cancel_requested:
            raise OperationCancelled()
        self._validate_operation(
            db, operation, operation.preview_digest, target_identity, accepted=True
        )
        capture = operation.preview_json["captures"][branch_id]
        if self._branch_guard(db, operation.project_id, branch_id) != capture["guard"]:
            raise RevisionConflict(
                "The branch checkpoint or language identity changed after preview."
            )
        return operation, capture

    def _receipt(self, db, operation, child):
        if child.get("session_deleted"):
            return {}
        capture = (operation.preview_json.get("captures") or {}).get(child["branch_id"]) or {}
        if capture.get("refresh"):
            receipt = db.scalar(
                select(m.ApiIdempotency).where(
                    m.ApiIdempotency.principal_subject == operation.principal_subject,
                    m.ApiIdempotency.operation_id == "executeProjectRefreshChild",
                    m.ApiIdempotency.idempotency_key
                    == _key(operation.id, child["branch_id"], child["attempt"]),
                )
            )
            result = (
                (receipt.response_json or {}) if receipt and receipt.state == "completed" else {}
            )
            return {"job_id": result["job_id"]} if result.get("job_id") else {}
        if capture.get("plan"):
            job_id = db.scalar(
                select(m.WorkflowExecutionPlan.resulting_job_id)
                .join(
                    m.TranslationProjectBranch,
                    m.TranslationProjectBranch.session_id == m.WorkflowExecutionPlan.session_id,
                )
                .where(
                    m.WorkflowExecutionPlan.id == capture["plan"]["plan_id"],
                    m.WorkflowExecutionPlan.session_id == child["session_id"],
                    m.TranslationProjectBranch.id == child["branch_id"],
                    m.TranslationProjectBranch.project_id == operation.project_id,
                    m.TranslationProjectBranch.session_id == child["session_id"],
                )
            )
            return {"job_id": job_id} if job_id else {}
        receipt = db.scalar(
            select(m.ApiIdempotency).where(
                m.ApiIdempotency.principal_subject == operation.principal_subject,
                m.ApiIdempotency.operation_id == "executeProjectGenerationChild",
                m.ApiIdempotency.idempotency_key
                == _key(operation.id, child["branch_id"], child["attempt"]),
            )
        )
        result = (receipt.response_json or {}) if receipt and receipt.state == "completed" else {}
        return (
            {"job_id": result["job_id"], "generation_run_id": result["id"]}
            if result.get("job_id")
            else {}
        )

    def _start_child(self, operation_id, child, principal, target_identity, accepted):
        with self.database.session() as db:
            operation = self._owned(db, operation_id, principal, target_identity, ProjectAction.RUN)
            receipt = self._receipt(db, operation, child)
            if receipt:
                return receipt
            capture = deepcopy(operation.preview_json["captures"][child["branch_id"]])
        required = capture["public"].get("required_confirmations", [])
        if set(required) - set(accepted):
            raise ProjectOperationError(
                "confirmation_required",
                "Accept every confirmation disclosed by this child preview.",
            )
        child_key = _key(operation_id, child["branch_id"], child["attempt"])
        if capture.get("refresh"):
            return self._start_refresh_child(
                operation_id, child, capture, principal, target_identity
            )
        if capture.get("plan"):
            plan = capture["plan"]
            with execution_actor_scope(self._context(principal).actor):
                response, _status, _replayed = self.services.workflow_plans.execute(
                    principal=principal,
                    target_identity=target_identity,
                    plan_id=plan["plan_id"],
                    supplied_digest=plan["plan_digest"],
                    accepted_confirmations=required,
                    idempotency_key=child_key,
                    authorization_guard=lambda db: self._owned(
                        db, operation_id, principal, target_identity, ProjectAction.RUN
                    ),
                    execution_guard=lambda db: self._enqueue_guard(
                        db, operation_id, child["branch_id"], principal, target_identity
                    ),
                    # The operation it belongs to was accepted in time.
                    check_expiry=False,
                )
            return {"job_id": response["id"]}
        generation_guard = capture["generation_guard"]
        mode = generation_guard.get("mode", "all")
        stale_only = mode == "missing"
        sid = capture["guard"]["session_id"]
        fresh_prepared = None
        try:
            with execution_actor_scope(self._context(principal).actor):

                def before_preparation_io() -> None:
                    with self.database.snapshot_session() as snapshot_db:
                        self._enqueue_guard(
                            snapshot_db,
                            operation_id,
                            child["branch_id"],
                            principal,
                            target_identity,
                        )

                try:
                    fresh_prepared = self.services.generation.prepare_start(
                        sid,
                        speech_plan_revision_id=generation_guard["revision_id"],
                        stale_only=stale_only,
                        expected_selection_hash=generation_guard.get("selection_hash")
                        if stale_only
                        else None,
                        before_io=before_preparation_io,
                    )
                except (ValueError, KeyError):
                    with self.database.snapshot_session() as snapshot_db:
                        current_operation = self._owned(
                            snapshot_db,
                            operation_id,
                            principal,
                            target_identity,
                            ProjectAction.RUN,
                        )
                        receipt = self._receipt(snapshot_db, current_operation, child)
                    if receipt:
                        return receipt
                    raise

                with self.database.immediate_session() as db:
                    self._owned(db, operation_id, principal, target_identity, ProjectAction.RUN)
                    reservation = self.services.idempotency.begin(
                        db,
                        principal=principal,
                        operation_id="executeProjectGenerationChild",
                        idempotency_key=child_key,
                        payload={"operation_id": operation_id, "branch_id": child["branch_id"]},
                    )
                    if reservation.replayed:
                        response = reservation.response[0]
                    else:
                        preview_prepared = capture.get("prepared")
                        for field in (
                            "snapshot_input_hash",
                            "snapshot_guard",
                            "snapshot_source_run_id",
                            "speech_plan_revision_id",
                            "settings_source_identity",
                        ):
                            expected = (
                                generation_guard.get(field)
                                if preview_prepared is None
                                else preview_prepared.get(field)
                            )
                            if stable_hash(fresh_prepared.get(field)) != stable_hash(expected):
                                raise RevisionConflict(
                                    "The generation snapshot or settings source changed after preview."
                                )
                        _operation, current_capture = self._enqueue_guard(
                            db, operation_id, child["branch_id"], principal, target_identity
                        )
                        guard = current_capture["generation_guard"]
                        sid = current_capture["guard"]["session_id"]
                        plan = db.scalar(
                            select(m.GenerationPlan).where(m.GenerationPlan.session_id == sid)
                        )
                        review = db.get(m.SpeechPlanReview, guard["revision_id"])
                        source = selected_text(self.services, sid) or {}
                        source_artifact = db.get(m.Artifact, str(source.get("artifact_id") or ""))
                        source = {
                            **source,
                            "content_hash": (
                                source_artifact.content_hash if source_artifact else None
                            ),
                        }
                        if (
                            plan is None
                            or plan.active_revision_id != guard["revision_id"]
                            or review is None
                            or not signature_matches(
                                db,
                                guard["revision_id"],
                                review.content_hash,
                                live=guard["content_signature"],
                            )
                            or plan_signature(db, guard["revision_id"])
                            != guard["content_signature"]
                            or {key: source.get(key) for key in ("artifact_id", "content_hash")}
                            != guard["current_input"]
                        ):
                            raise RevisionConflict(
                                "Speech input, content, or review changed after preview."
                            )
                        fresh, _ = self.services.workspace_settings.resolve_in_session(db, sid)
                        expected_settings_hash = (
                            generation_guard.get("resolved_settings_hash")
                            if preview_prepared is None
                            else stable_hash(preview_prepared["resolved_for_new"][0])
                        )
                        if stable_hash(fresh) != expected_settings_hash:
                            raise RevisionConflict("Generation settings changed after preview.")
                        response = self.services.generation.start_in_session(
                            db, sid, prepared=fresh_prepared
                        )
                        self.services.idempotency.complete(
                            db,
                            reservation,
                            response=response,
                            status_code=202,
                            resource_kind="generation_run",
                            resource_id=response["id"],
                        )
                return {"job_id": response["job_id"], "generation_run_id": response["id"]}
        finally:
            if fresh_prepared is not None:
                self.services.generation.cleanup_prepared_start(fresh_prepared)

    def _start_refresh_child(self, operation_id, child, capture, principal, target_identity):
        branch_id = child["branch_id"]
        child_key = _key(operation_id, branch_id, child["attempt"])
        with execution_actor_scope(self._context(principal).actor):
            refresh_capture = capture["refresh"]
            with self.database.snapshot_session() as settings_db:
                resolved_settings, current_fingerprint = capture_refresh_settings(
                    self.services.workspace_settings,
                    settings_db,
                    capture["guard"]["session_id"],
                )
                approved_fingerprint = refresh_capture.get("settings_fingerprint")
                if approved_fingerprint and current_fingerprint != approved_fingerprint:
                    raise RevisionConflict("The refresh settings changed after preview.")
            if refresh_makes_speech(refresh_capture["outputs"]):
                selection = refresh_selection_view(
                    self.services,
                    capture["guard"]["session_id"],
                    refresh_capture["speech_plan_revision_id"],
                    resolved_snapshot=resolved_settings,
                )
                if selection.get("selection_hash") != refresh_capture["selection_hash"]:
                    raise RevisionConflict(
                        "The speech plan, audio selection, or settings changed after preview."
                    )
            probed_video_target = None
            if "dub_video" in list(refresh_capture.get("outputs") or []):
                with self.database.snapshot_session() as video_db:
                    probed_video_target = self._require_video_target(
                        video_db, capture["guard"]["session_id"]
                    )
            with self.database.immediate_session() as db:
                self._owned(db, operation_id, principal, target_identity, ProjectAction.RUN)
                reservation = self.services.idempotency.begin(
                    db,
                    principal=principal,
                    operation_id="executeProjectRefreshChild",
                    idempotency_key=child_key,
                    payload={
                        "operation_id": operation_id,
                        "branch_id": branch_id,
                    },
                )
                if reservation.replayed:
                    return reservation.response[0]
                operation, current_capture = self._enqueue_guard(
                    db, operation_id, branch_id, principal, target_identity
                )
                refresh_capture = current_capture["refresh"]
                session_id = current_capture["guard"]["session_id"]
                self._refresh_execute_guard(
                    db,
                    branch_id,
                    session_id,
                    refresh_capture,
                    probed_video_target=probed_video_target,
                )
                note = str(refresh_capture.get("override_note") or "").strip()
                holds = live_holds_for_branch(db, branch_id)
                if holds:
                    attribution = attribution_from_principal(principal, note=note)
                    for hold_data in holds:
                        hold = db.get(m.TranslationBranchHold, hold_data["id"])
                        if hold is None:
                            continue
                        record_hold_override(
                            db,
                            hold,
                            operation_id=operation_id,
                            note=note,
                            attribution=attribution,
                        )
                snapshot, _settings_hash = self.services.workspace_settings.resolve_in_session(
                    db, session_id
                )
                current_settings_fingerprint = refresh_settings_fingerprint(
                    self.services.workspace_settings, db, session_id
                )
                approved_settings_fingerprint = str(refresh_capture["settings_fingerprint"])
                if current_settings_fingerprint != approved_settings_fingerprint:
                    raise RevisionConflict("The refresh settings changed after preview.")
                job = self.services.jobs.enqueue_in_session(
                    db,
                    "outputs.refresh",
                    {
                        "session_id": session_id,
                        "branch_id": branch_id,
                        "operation_id": operation_id,
                        "translation_artifact_id": refresh_capture["translation_artifact_id"],
                        "speech_plan_revision_id": refresh_capture["speech_plan_revision_id"],
                        "speech_plan_signature": refresh_capture["speech_plan_signature"],
                        "selection_hash": refresh_capture["selection_hash"],
                        "settings_fingerprint": approved_settings_fingerprint,
                        "video_target": dict(refresh_capture.get("video_target") or {}),
                        "outputs": list(refresh_capture["outputs"]),
                        "audio_mode": refresh_capture["audio_mode"],
                        "override_hold_ids": list(refresh_capture["override_hold_ids"]),
                        "override_note": refresh_capture["override_note"],
                    },
                    session_id=session_id,
                    resource_keys=self._refresh_resource_keys(
                        session_id, snapshot, refresh_capture["outputs"]
                    ),
                )
                response = {"job_id": job.id}
                self.services.idempotency.complete(
                    db,
                    reservation,
                    response=response,
                    status_code=202,
                    resource_kind="job",
                    resource_id=job.id,
                )
                return response

    def _link_child(self, operation_id, branch_id, outcome, principal, target_identity):
        with self.database.immediate_session() as db:
            operation = self._owned(db, operation_id, principal, target_identity, ProjectAction.RUN)
            children = deepcopy(operation.children_json)
            child = next(row for row in children if row["branch_id"] == branch_id)
            child.update(outcome)
            if operation.cancel_requested and child.get("job_id"):
                self._request_child_cancel(db, child)
            operation.children_json = children
            operation.updated_at = m.utcnow()
            operation.revision += 1

    def _request_child_cancel(self, db, child):
        job = db.get(m.Job, child["job_id"]) if child.get("job_id") else None
        if job is None or job.status not in {"queued", "running", "retrying", "cancel_requested"}:
            return
        run = (
            db.get(m.GenerationRun, child["generation_run_id"])
            if child.get("generation_run_id")
            else None
        )
        if (
            run
            and run.job_id == job.id
            and run.session_id == child["session_id"]
            and run.status not in {"completed", "failed", "canceled"}
        ):
            self.services.generation.cancel_in_session(db, run.id)
        else:
            self.services.jobs.request_cancel_in_session(db, job.id)

    def _recording_is_missing(self, capture: dict, principal: Principal) -> bool:
        """A language that had nothing to do when it was looked at may have by now."""
        guard = capture.get("generation_guard")
        if not guard:
            return False
        with execution_actor_scope(self._context(principal).actor):
            selection = self.services.generation.preview_selection(
                capture["guard"]["session_id"],
                speech_plan_revision_id=guard["revision_id"],
                stale_only=True,
            )
        return int(selection["generate_count"]) > 0

    def execute(
        self,
        operation_id: str,
        supplied_digest: str,
        accepted_confirmations: list[str],
        *,
        principal: Principal,
        target_identity: dict,
        idempotency_key: object,
    ) -> dict:
        with self.database.immediate_session() as db:
            operation = self._owned(
                db, operation_id, principal, target_identity, ProjectAction.RUN, write=True
            )
            self._validate_operation(db, operation, supplied_digest, target_identity)
            reservation = self.services.idempotency.begin(
                db,
                principal=principal,
                operation_id="executeProjectOperation",
                idempotency_key=idempotency_key,
                payload={
                    "id": operation_id,
                    "digest": supplied_digest,
                    "accepted_confirmations": sorted(set(accepted_confirmations)),
                },
            )
            children = deepcopy(operation.children_json)
            captures = (operation.preview_json or {}).get("captures") or {}
            required = {
                value
                for child in children
                if child["eligible"]
                for value in (captures.get(child["branch_id"], {}).get("public") or {}).get(
                    "required_confirmations", []
                )
            }
            if required - set(accepted_confirmations):
                raise ProjectOperationError(
                    "confirmation_required", "Accept every confirmation disclosed in this preview."
                )
            if not reservation.replayed:
                self.services.idempotency.complete(
                    db,
                    reservation,
                    response={"id": operation_id},
                    status_code=202,
                    resource_kind="project_operation",
                    resource_id=operation_id,
                )
            if not operation.cancel_requested:
                operation.status = "running"
                operation.updated_at = m.utcnow()
        with self._at_work(operation_id):
            self._start_children(
                operation_id,
                children,
                captures,
                principal,
                target_identity,
                accepted_confirmations,
            )
        return self.get(operation_id, principal=principal, target_identity=target_identity)

    @contextmanager
    def _at_work(self, operation_id: str) -> Iterator[None]:
        """Say that a start is still at work, however long a language takes to prepare.

        Others give it up for lost only after a silence, so only when it has stopped.
        """
        done = Event()

        def beat() -> None:
            while not done.wait(_HEARTBEAT_SECONDS):
                try:
                    with self.database.immediate_session() as db:
                        operation = db.get(m.TranslationProjectOperation, operation_id)
                        if operation is not None:
                            operation.updated_at = m.utcnow()
                except Exception:  # noqa: BLE001 - the next beat tries again
                    logger.debug("A start could not be marked as at work.", exc_info=True)

        thread = Thread(target=beat, name="project-operation-at-work", daemon=True)
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join()

    def _start_children(
        self,
        operation_id,
        children,
        captures,
        principal,
        target_identity,
        accepted_confirmations,
    ) -> None:
        outcome: dict
        for child in children:
            if child["state"] not in {"existing", "pending"}:
                continue
            try:
                if child["state"] == "existing":
                    if not self._recording_is_missing(
                        captures.get(child["branch_id"]) or {}, principal
                    ):
                        continue
                    outcome = {
                        "state": "blocked",
                        "reason": "A recording was removed after this was looked at. Look again.",
                    }
                else:
                    outcome = self._start_child(
                        operation_id, child, principal, target_identity, accepted_confirmations
                    )
                    outcome["state"] = "queued"
            except OperationCancelled as error:
                outcome = {"state": "canceled", "reason": str(error)}
            except (PermissionError, ProjectNotFound):
                raise
            except ReviewHoldActive as error:
                outcome = {
                    "state": "blocked",
                    "reason": str(error),
                    "holds": error.holds,
                }
            except (RevisionConflict, WorkflowPlanError, ValueError, KeyError) as error:
                outcome = {"state": "blocked", "reason": str(error)}
                if isinstance(error, (ProjectOperationError, WorkflowPlanError)):
                    outcome["error"] = {
                        "code": error.code,
                        "message": str(error),
                        **({"details": error.details} if error.details else {}),
                    }
            self._link_child(operation_id, child["branch_id"], outcome, principal, target_identity)

    @staticmethod
    def _submission_ended(operation) -> bool:
        """The start stopped half way, and it is too late to send the same one again."""
        now = m.utcnow()
        return (
            operation.status != "preview"
            and _aware(operation.expires_at) <= now
            and _aware(operation.updated_at) + _SUBMISSION_SILENCE <= now
        )

    def _child_view(self, db, operation, stored):
        child = deepcopy(stored)
        if child.get("session_deleted"):
            return child
        if child["state"] == "existing":
            return child
        child.update(self._receipt(db, operation, child))
        job = (
            db.scalar(
                select(m.Job)
                .join(
                    m.TranslationProjectBranch,
                    m.TranslationProjectBranch.session_id == m.Job.session_id,
                )
                .where(
                    m.Job.id == child["job_id"],
                    m.Job.session_id == child["session_id"],
                    m.TranslationProjectBranch.id == child["branch_id"],
                    m.TranslationProjectBranch.project_id == operation.project_id,
                    m.TranslationProjectBranch.session_id == child["session_id"],
                )
            )
            if child.get("job_id")
            else None
        )
        if not job:
            if child.get("job_id"):
                child.update(state="failed", reason="The child job is unavailable.")
            elif child["state"] == "pending" and self._submission_ended(operation):
                child.update(state="blocked", reason=_NOT_SUBMITTED)
            return child
        child["progress"] = job.progress
        result = job.result_json or {}
        error_view = (
            {"code": job.error_code, "message": job.error_message}
            if job.error_code or job.error_message
            else None
        )
        if error_view is not None and isinstance(result, dict):
            if job.error_code == "translation_moved" and "selected_translation" in result:
                error_view["details"] = result
            elif job.error_code == "review_hold_active" and isinstance(result.get("holds"), list):
                error_view["details"] = {"holds": result["holds"]}
                child["holds"] = result["holds"]
        child["error"] = error_view
        run = (
            db.scalar(
                select(m.GenerationRun).where(
                    m.GenerationRun.id == child["generation_run_id"],
                    m.GenerationRun.session_id == child["session_id"],
                )
            )
            if child.get("generation_run_id")
            else None
        )
        dispatch = None
        for key in ("dispatch_run_id", "run_id", "id"):
            candidate_id = str(result.get(key) or "")
            if not candidate_id:
                continue
            dispatch = db.scalar(
                select(m.DispatchRun).where(
                    m.DispatchRun.id == candidate_id,
                    m.DispatchRun.session_id == child["session_id"],
                )
            )
            if dispatch is not None:
                break
        if (
            dispatch
            and dispatch.session_id == child["session_id"]
            and dispatch.kind == "translation"
        ):
            child.update(
                dispatch_run_id=dispatch.id,
                run_id=dispatch.id,
                manual_resume_required=dispatch.status != "completed",
            )
            if dispatch.status == "failed":
                child["state"] = "failed"
                return child
            if dispatch.status in _DISPATCH_RUNS_NOT_RESUMED and dispatch.status != "completed":
                child["state"] = "canceled" if dispatch.status == "cancelled" else "failed"
                child["manual_resume_required"] = False
                if dispatch.status == "superseded":
                    child["reason"] = "The translation agent run was superseded."
                return child
            if dispatch.status != "completed":
                child["state"] = "awaiting_agent"
                return child
            result = {"artifact_id": dispatch.result_artifact_id}
        state = run.status if run else job.status
        child["state"] = {
            "queued": "queued",
            "running": "running",
            "retrying": "running",
            "cancel_requested": "canceling",
            "canceled": "canceled",
            "failed": "failed",
            "partial": "failed",
            "completed": "completed",
            "succeeded": "completed",
            "paused": "running",
        }.get(state, "running")
        if operation.action == "refresh_outputs":
            if child["state"] == "completed":
                child["result"] = {
                    "outputs": list(result.get("outputs") or []),
                    "operation_id": result.get("operation_id"),
                    "translation_artifact_id": result.get("translation_artifact_id"),
                    "translation_revision": result.get("translation_revision"),
                }
            return child
        if child["state"] == "completed" and operation.action != "generate":
            if operation.action == "export":
                child.update(self._export_result(db, operation, child, job, result))
                return child
            artifact = db.scalar(
                select(m.Artifact).where(
                    m.Artifact.id == str(result.get("artifact_id") or ""),
                    m.Artifact.session_id == child["session_id"],
                )
            )
            matches = bool(artifact and artifact.session_id == child["session_id"])
            if operation.action == "translate" and artifact:
                language = (artifact.metadata_json or {}).get("language")
                source_id = (artifact.metadata_json or {}).get("source_artifact_id")
                guard = operation.preview_json["captures"][child["branch_id"]]["guard"]
                matches = (
                    matches
                    and artifact.role == "translation"
                    and artifact.state in {"current", "stale"}
                )
                try:
                    language_matches = bool(language) and canonical_language(
                        str(language)
                    ) == canonical_language(child["target_language"])
                    file_exists = self.services.paths.managed_path(artifact.relative_path).is_file()
                except ValueError:
                    language_matches, file_exists = False, False
                matches = (
                    matches and language_matches and file_exists and bool(artifact.content_hash)
                )
                matches = matches and source_id == guard["checkpoint_artifact_id"]
                matches = (
                    matches
                    and db.get(m.ArtifactEdge, (guard["checkpoint_artifact_id"], artifact.id))
                    is not None
                )
                matches = matches and _aware(artifact.created_at) >= _aware(job.created_at)
            if not matches:
                child.update(
                    state="failed", reason="The completed child has no matching produced artifact."
                )
            else:
                child["result"] = {
                    "artifact_id": artifact.id,
                    "content_hash": artifact.content_hash,
                    "download_url": f"/api/v1/artifacts/{artifact.id}/content",
                }
        return child

    def _export_result(self, db, operation, child, job, result):
        capture = operation.preview_json["captures"][child["branch_id"]]
        plan = db.scalar(
            select(m.WorkflowExecutionPlan)
            .join(
                m.TranslationProjectBranch,
                m.TranslationProjectBranch.session_id == m.WorkflowExecutionPlan.session_id,
            )
            .where(
                m.WorkflowExecutionPlan.id == capture["plan"]["plan_id"],
                m.WorkflowExecutionPlan.session_id == child["session_id"],
                m.TranslationProjectBranch.id == child["branch_id"],
                m.TranslationProjectBranch.project_id == operation.project_id,
                m.TranslationProjectBranch.session_id == child["session_id"],
            )
        )
        if plan is None:
            return {
                "state": "failed",
                "reason": "An export artifact does not match the captured job settings or output role.",
            }
        payload = ((plan.plan_json or {}).get("_execution") or {}).get("payload") or {}
        settings = payload.get("settings") or {}
        artifact_ids = result.get("artifact_ids") or (
            [result["artifact_id"]] if result.get("artifact_id") else []
        )
        if not isinstance(artifact_ids, list) or not artifact_ids:
            return {"state": "failed", "reason": "The export produced no artifact receipts."}
        outputs = []
        for artifact_id in artifact_ids:
            artifact = db.scalar(
                select(m.Artifact)
                .join(
                    m.TranslationProjectBranch,
                    m.TranslationProjectBranch.session_id == m.Artifact.session_id,
                )
                .where(
                    m.Artifact.id == str(artifact_id),
                    m.Artifact.session_id == child["session_id"],
                    m.TranslationProjectBranch.id == child["branch_id"],
                    m.TranslationProjectBranch.project_id == operation.project_id,
                    m.TranslationProjectBranch.session_id == child["session_id"],
                )
            )
            if (
                artifact is None
                or artifact.session_id != child["session_id"]
                or artifact.state not in {"current", "stale"}
                or not artifact.role.startswith("export")
                or not artifact.content_hash
                or artifact.settings_hash != stable_hash(settings)
                or _aware(artifact.created_at) < _aware(job.created_at)
            ):
                return {
                    "state": "failed",
                    "reason": "An export artifact does not match the captured job settings or output role.",
                }
            try:
                exists = self.services.paths.managed_path(artifact.relative_path).is_file()
            except ValueError:
                exists = False
            if not exists:
                return {
                    "state": "failed",
                    "reason": "The export artifact is missing.",
                }
            outputs.append(
                {
                    "artifact_id": artifact.id,
                    "content_hash": artifact.content_hash,
                    "download_url": f"/api/v1/artifacts/{artifact.id}/content",
                }
            )
        return {
            "result": {
                **outputs[0],
                "artifact_ids": [item["artifact_id"] for item in outputs],
                "artifacts": outputs,
            }
        }

    def _operation_view_in_session(self, db, operation) -> dict:
        children = [self._child_view(db, operation, child) for child in operation.children_json]
        captures = (operation.preview_json or {}).get("captures") or {}
        for child in children:
            capture = captures.get(child["branch_id"])
            if capture is not None and "public" in capture and "preview" not in child:
                child["preview"] = capture["public"]
        active = any(
            child["state"] in {"queued", "running", "canceling", "awaiting_agent"}
            for child in children
        )
        success = any(child["state"] in {"completed", "existing"} for child in children)
        failed = any(child["state"] in {"failed", "blocked", "skipped"} for child in children)
        canceled = any(child["state"] == "canceled" for child in children)
        pending = any(child["state"] == "pending" for child in children)
        if operation.status == "preview":
            status = "preview"
        elif active or pending:
            status = "canceling" if operation.cancel_requested else "running"
        elif failed or canceled:
            if canceled and not failed and not success:
                status = "canceled"
            else:
                status = "partial" if success else "failed"
        else:
            status = "completed"
        return {
            "id": operation.id,
            "project_id": operation.project_id,
            "action": operation.action,
            "export_kind": operation.preview_json["export_kind"],
            "status": status,
            "preview_digest": operation.preview_digest,
            "revision": operation.revision,
            "expected_project_revision": operation.preview_json["project_revision"],
            "created_at": operation.created_at.isoformat(),
            "expires_at": operation.expires_at.isoformat(),
            "expired": _aware(operation.expires_at) <= m.utcnow(),
            "cancel_requested": operation.cancel_requested,
            "previous_operation_id": operation.preview_json.get("previous_operation_id"),
            "eligible_count": sum(child["eligible"] for child in children),
            "skipped_count": sum(child["state"] in {"skipped", "blocked"} for child in children),
            "existing_count": sum(child["state"] == "existing" for child in children),
            "retrying_count": sum(child["eligible"] and child["attempt"] > 1 for child in children),
            "child_job_count": sum(child["eligible"] for child in children),
            "children": children,
        }

    def require_export_operation_access(
        self,
        db,
        operation_id,
        principal,
        target_identity,
        action=ProjectAction.READ,
        *,
        write=False,
    ) -> None:
        self._context(principal)
        row = db.execute(
            select(
                m.TranslationProjectOperation.project_id,
                m.TranslationProjectOperation.action,
                m.TranslationProjectOperation.target_instance_id,
            ).where(m.TranslationProjectOperation.id == operation_id)
        ).one_or_none()
        if row is None:
            raise ProjectOperationError("not_found", "Project operation not found.", 404)
        self._authorize(db, row.project_id, principal, action, write=write)
        if row.action != "export":
            raise ProjectOperationError("not_found", "Project operation not found.", 404)
        if row.target_instance_id != str(target_identity.get("instance_id") or ""):
            raise ProjectOperationError(
                "target_identity_mismatch", "The operation belongs to another instance."
            )

    def get(self, operation_id: str, *, principal: Principal, target_identity: dict) -> dict:
        with self.database.session() as db:
            operation = self._owned(db, operation_id, principal, target_identity)
            response = self._operation_view_in_session(db, operation)
        return self.services.redactor.redact_value(response)

    def recent(
        self, project_id: str, *, principal: Principal, target_identity: dict, limit: int = 20
    ) -> dict:
        """What this person began in the project, newest first.

        The same operations that ``get`` gives them one by one, without what the
        previews captured. A preview that ran out cannot be used and is left out.
        """
        operations = m.TranslationProjectOperation
        with self.database.session() as db:
            self._authorize(db, project_id, principal)
            rows = db.scalars(
                select(operations)
                .where(
                    operations.project_id == project_id,
                    operations.principal_subject == principal.subject,
                    operations.target_instance_id == str(target_identity.get("instance_id") or ""),
                    (operations.status != "preview") | (operations.expires_at > m.utcnow()),
                )
                .order_by(operations.created_at.desc(), operations.id.desc())
                .limit(limit)
            )
            return {"items": [self._operation_line(db, operation) for operation in rows]}

    def _operation_line(self, db, operation) -> dict:
        view = self._operation_view_in_session(db, operation)
        states = [child["state"] for child in view["children"]]
        ended = view["status"] in {"completed", "partial", "failed", "canceled"}
        return {
            **{
                key: view[key]
                for key in (
                    "id",
                    "action",
                    "status",
                    "created_at",
                    "expires_at",
                    "eligible_count",
                    "skipped_count",
                    "existing_count",
                )
            },
            "finished_at": self._ended_at(db, operation, view["children"]) if ended else None,
            "completed_count": states.count("completed"),
            "failed_count": states.count("failed"),
        }

    @staticmethod
    def _ended_at(db, operation, children) -> str:
        """When the last language was done; without any work, when that was noted."""
        jobs = [child["job_id"] for child in children if child.get("job_id")]
        by_hand = [child["dispatch_run_id"] for child in children if child.get("dispatch_run_id")]
        ends = [
            *db.scalars(select(m.Job.finished_at).where(m.Job.id.in_(jobs))),
            *db.scalars(select(m.DispatchRun.updated_at).where(m.DispatchRun.id.in_(by_hand))),
        ]
        known = [_aware(value) for value in ends if value is not None]
        return max(known, default=_aware(operation.updated_at)).isoformat()

    def get_export_receipts(
        self, operation_id: str, *, principal: Principal, target_identity: dict
    ) -> dict:
        with self.database.session() as db:
            self.require_export_operation_access(db, operation_id, principal, target_identity)
            operation = db.get(m.TranslationProjectOperation, operation_id)
            if operation is None:
                raise ProjectOperationError("not_found", "Project operation not found.", 404)
            response = self._operation_view_in_session(db, operation)
        return self.services.redactor.redact_value(response)

    def cancel(
        self,
        operation_id: str,
        *,
        principal: Principal,
        target_identity: dict,
        idempotency_key: object,
    ) -> dict:
        with self.database.immediate_session() as db:
            operation = self._owned(
                db, operation_id, principal, target_identity, ProjectAction.CANCEL_OWN, write=True
            )
            reservation = self.services.idempotency.begin(
                db,
                principal=principal,
                operation_id="cancelProjectOperation",
                idempotency_key=idempotency_key,
                payload={"id": operation_id},
            )
            if reservation.replayed:
                return self.get(operation_id, principal=principal, target_identity=target_identity)
            children = deepcopy(operation.children_json)
            operation.cancel_requested = True
            operation.status = "canceling"
            for child in children:
                if child["state"] == "existing":
                    continue
                child.update(self._receipt(db, operation, child))
                job = db.get(m.Job, child["job_id"]) if child.get("job_id") else None
                if job and job.status in {"queued", "running", "retrying", "cancel_requested"}:
                    self._request_child_cancel(db, child)
                elif not job and child["state"] == "pending":
                    child["state"] = "canceled"
            operation.children_json = children
            operation.updated_at = m.utcnow()
            operation.revision += 1
            if not reservation.replayed:
                self.services.idempotency.complete(
                    db,
                    reservation,
                    response={"id": operation_id},
                    status_code=200,
                    resource_kind="project_operation",
                    resource_id=operation_id,
                )
        return self.get(operation_id, principal=principal, target_identity=target_identity)

    def retry_preview(
        self,
        operation_id: str,
        *,
        principal: Principal,
        target_identity: dict,
        expected_project_revision: int,
        idempotency_key: object,
    ) -> dict:
        with self.database.session() as db:
            stored = self._owned(db, operation_id, principal, target_identity, ProjectAction.RUN)
            refresh_request = (stored.preview_json or {}).get("refresh_request")
            stored_mode = (stored.preview_json or {}).get("mode") or "missing"
        previous = self.get(operation_id, principal=principal, target_identity=target_identity)
        surviving_branch_ids = [
            child["branch_id"] for child in previous["children"] if not child.get("session_deleted")
        ]
        # "Everything again" stays that when the ones that failed are tried again.
        extra: dict = {"mode": stored_mode}
        if previous["action"] == "refresh_outputs" and isinstance(refresh_request, dict):
            expected_translations = refresh_request["expected_translation_artifact_ids"]
            extra |= {
                "expected_translation_artifact_ids": {
                    branch_id: expected_translations[branch_id]
                    for branch_id in surviving_branch_ids
                    if branch_id in expected_translations
                },
                "outputs": refresh_request["outputs"],
                "override_hold_ids": refresh_request["override_hold_ids"],
                "override_note": refresh_request["override_note"],
            }
        return self.preview(
            previous["project_id"],
            surviving_branch_ids,
            expected_project_revision=expected_project_revision,
            action=previous["action"],
            export_kind=previous["export_kind"],
            principal=principal,
            target_identity=target_identity,
            idempotency_key=idempotency_key,
            _retry_from=previous,
            **extra,
        )
