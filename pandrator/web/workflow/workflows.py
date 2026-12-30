"""Source-aware workflow snapshots and prerequisite-safe stage queuing."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..access.contracts import AccessContext, ProjectAction
from ..access.job_policy import JobAction, JobNotFound, require_job_access
from ..access.session_policy import require_session_access
from ..accounts.execution_actor import execution_actor_scope
from ..db.database import Database
from ..db.models import Job
from ..generation.workflow_generation_preflight import (
    validate_generation_language_payload_for_session,
)
from ..jobs.jobs import JobQueue
from ..ownership.job_identity import job_ownership
from ..providers.installed_speech_model import ManagerInventory, keep_installed_model
from ..settings.workflow_resolution_types import ResolvedWorkflowStage as ResolvedWorkflowStage
from ..settings.workflow_stage_types import stage_key_from_input
from ..settings.workflow_stages import (
    AUDIOBOOK_STAGES,
    DUBBING_STAGES,
    MEDIA_EDIT_STAGES,
    SUBTITLE_STAGES,
)
from ..settings.workspace_settings import WorkspaceSettingsService
from .voice_confirmation import refuse_unconfirmed_voice
from .workflow_resolution import (
    resolve_workflow_stage_in_session,
    stage_speech_choice,
)
from .workflow_snapshot import (
    build_workflow_snapshot,
    resolve_generation_input,
)

# A job in one of these states still holds or awaits its run.
_ACTIVE_JOB_STATUSES = ("queued", "running", "cancel_requested")
# Generate audio is also running while audio is generated or repaired without
# its continuation, for example from the review page or after a resume.
_GENERATION_JOB_KINDS = ("generation.admit", "generation.run", "generation.repair-existing")


class StageAlreadyRunning(ValueError):
    """A run of the stage is queued or running; a second one would repeat it."""

    code = "stage_already_running"

    def __init__(self, stage_key: str, title: str, job_id: str) -> None:
        self.stage_key = stage_key
        self.job_id = job_id
        super().__init__(
            f"{title} is already queued or running. Wait for it to finish, or "
            "cancel it in Activity & logs, then run it again."
        )


def _require_idle_stage(
    session: Session, session_id: str, stage_key: str, workflow_kind: str
) -> None:
    """Refuse a run of a stage that has a queued or running job in the session.

    Call it in the writer that enqueues, so two requests cannot both find the
    stage idle. A workflow continuation counts as a run of its target stage
    only: a stage that it may prepare on the way can still be queued behind it.
    """
    stage_key = stage_key_from_input(stage_key)
    if stage_key == "export":
        # Exports of other formats or versions are queued side by side.
        return
    stages = {
        "audiobook": AUDIOBOOK_STAGES,
        "subtitles": SUBTITLE_STAGES,
        "media_edit": MEDIA_EDIT_STAGES,
    }.get(workflow_kind, DUBBING_STAGES)
    definition = next((item for item in stages if item.key == stage_key), None)
    if definition is None:
        return
    kinds = {"workflow.continue", definition.job_kind}
    if stage_key == "generate_audio":
        kinds.update(_GENERATION_JOB_KINDS)
    for job_id, kind, payload in session.execute(
        select(Job.id, Job.kind, Job.payload_json)
        .where(
            Job.session_id == session_id,
            Job.kind.in_(kinds),
            Job.status.in_(_ACTIVE_JOB_STATUSES),
        )
        .order_by(Job.created_at, Job.id)
    ):
        if kind == "workflow.continue":
            target = str((payload or {}).get("target_stage") or "generate_audio")
            if stage_key_from_input(target) != stage_key:
                continue
        raise StageAlreadyRunning(stage_key, definition.title, str(job_id))


class WorkflowService:
    def __init__(
        self,
        database: Database,
        jobs: JobQueue,
        manager_bridge: ManagerInventory | None = None,
    ):
        self.database = database
        self.jobs = jobs
        self.manager_bridge = manager_bridge

    def keep_installed_model(
        self, session_id: str, stage_key: str, settings: dict[str, Any] | None = None
    ) -> None:
        """Settle the speech model of a stage before its settings are captured.

        The text is cut to the length the model speaks well, so its
        preparation asks too; only the narration itself refuses without one.
        """
        if self.manager_bridge is None or stage_key not in {"prepare_text", "generate_audio"}:
            return
        keep_installed_model(
            WorkspaceSettingsService(self.database),
            self.manager_bridge,
            session_id,
            run_override=stage_speech_choice(settings),
            required=stage_key == "generate_audio",
        )

    def generation_input(self, session_id: str) -> dict[str, Any] | None:
        return resolve_generation_input(self.database, session_id)

    def snapshot(
        self, session_id: str, *, access_context: AccessContext | None = None
    ) -> dict[str, Any]:
        if access_context is not None:
            with execution_actor_scope(access_context.actor):
                return build_workflow_snapshot(
                    self.database, session_id, access_context=access_context
                )
        return build_workflow_snapshot(self.database, session_id, access_context=access_context)

    def resolve_stage(
        self,
        session_id: str,
        stage_key: str,
        settings: dict[str, Any] | None = None,
        *,
        continuation: bool = False,
        access_context: AccessContext | None = None,
        resolved_snapshot: dict[str, Any] | None = None,
        subtitle_settings_snapshot: dict[str, Any] | None = None,
    ) -> ResolvedWorkflowStage:
        """Capture coherent queue input; later edits affect only future runs."""
        with self.database.snapshot_session() as session:
            if access_context is not None:
                require_session_access(session, access_context, session_id, ProjectAction.RUN)
                with execution_actor_scope(access_context.actor):
                    return self._resolve_stage_in_session(
                        session,
                        session_id,
                        stage_key,
                        settings,
                        continuation=continuation,
                        resolved_snapshot=resolved_snapshot,
                        subtitle_settings_snapshot=subtitle_settings_snapshot,
                    )
            return self._resolve_stage_in_session(
                session,
                session_id,
                stage_key,
                settings,
                continuation=continuation,
                resolved_snapshot=resolved_snapshot,
                subtitle_settings_snapshot=subtitle_settings_snapshot,
            )

    def _resolve_stage_in_session(
        self,
        session: Session,
        session_id: str,
        stage_key: str,
        settings: dict[str, Any] | None,
        *,
        continuation: bool,
        resolved_snapshot: dict[str, Any] | None = None,
        subtitle_settings_snapshot: dict[str, Any] | None = None,
    ) -> ResolvedWorkflowStage:
        return resolve_workflow_stage_in_session(
            self.database,
            session,
            session_id,
            stage_key,
            settings,
            continuation=continuation,
            resolved_snapshot=resolved_snapshot,
            subtitle_settings_snapshot=subtitle_settings_snapshot,
        )

    def validate_generation_language_payload(
        self, session: Session, payload: dict[str, Any]
    ) -> None:
        """Preflight the exact selected language/model before a workflow enqueue.

        A pinned speech revision is checked through the same freezer used by the
        synthesis worker, but all settings are copied and the caller only reads
        database state. Unpinned multi-voice requests must first be prepared and
        reviewed because an assignment can select a different provider/model.
        """

        return validate_generation_language_payload_for_session(session, payload)

    def run_stage(
        self,
        session_id: str,
        stage_key: str,
        settings: dict[str, Any] | None = None,
    ) -> Job:
        """Preserve the WebUI contract while sharing pure resolution."""

        self.keep_installed_model(session_id, stage_key, settings)
        resolved = self.resolve_stage(
            session_id,
            stage_key,
            settings,
        )
        with self.database.immediate_session() as session:
            _require_idle_stage(session, session_id, stage_key, resolved.workflow_kind)
            return self.jobs.enqueue_in_session(
                session,
                resolved.job_kind,
                resolved.payload,
                session_id=session_id,
                resource_keys=list(resolved.resource_keys),
            )

    def run_stage_for_user(
        self,
        context: AccessContext,
        session_id: str,
        stage_key: str,
        settings: dict[str, Any] | None = None,
        *,
        ask_about_voice: bool = False,
    ) -> Job:
        """Resolve before the writer, then recheck current RUN at enqueue.

        ``ask_about_voice`` is set by the pages, which can put the question.
        """
        if type(context) is not AccessContext:
            raise TypeError("An access context is required.")
        with execution_actor_scope(context.actor):
            self.keep_installed_model(session_id, stage_key, settings)
        resolved = self.resolve_stage(
            session_id,
            stage_key,
            settings,
            access_context=context,
        )
        if ask_about_voice and stage_key == "generate_audio":
            with self.database.session() as session:
                refuse_unconfirmed_voice(
                    session,
                    WorkspaceSettingsService(self.database),
                    session_id,
                    resolved.payload,
                    run_values=settings,
                )
        with self.database.immediate_session() as session:
            require_session_access(session, context, session_id, ProjectAction.RUN)
            with execution_actor_scope(context.actor):
                if resolved.job_kind == "text.optimize_tts":
                    from ..access.source_preparation_policy import (
                        require_speech_optimization_access,
                    )

                    require_speech_optimization_access(
                        session,
                        session_id,
                        str(resolved.payload.get("source_artifact_id") or ""),
                        payload=resolved.payload,
                    )
                _require_idle_stage(session, session_id, stage_key, resolved.workflow_kind)
                return self.jobs.enqueue_in_session(
                    session,
                    resolved.job_kind,
                    resolved.payload,
                    session_id=session_id,
                    resource_keys=list(resolved.resource_keys),
                )

    def decide_video_tail_for_user(self, context: AccessContext, job_id: str, action: str) -> Job:
        """Recheck RUN in the actual writer before state or continuation replay."""
        if type(context) is not AccessContext:
            raise TypeError("An access context is required.")
        with self.database.immediate_session() as session, execution_actor_scope(context.actor):
            previous = require_job_access(session, context, job_id, JobAction.RUN)
            if previous.project_id is None or previous.session_id is None:
                raise JobNotFound()
            return self._decide_video_tail_in_session(session, previous, action, context=context)

    def _decide_video_tail_in_session(
        self,
        session: Session,
        previous: Job,
        action: str,
        *,
        context: AccessContext | None = None,
    ) -> Job:
        if action not in ("stop", "extend"):
            raise ValueError("Choose stop or extend for the video duration warning.")
        if (
            previous.kind not in {"export.create", "export.variant"}
            or previous.status != "failed"
            or previous.error_code != "VideoTailExtensionRequired"
        ):
            raise ValueError("This export is not waiting for a video duration decision.")
        owner = job_ownership(session, previous)
        result = dict(previous.result_json or {})
        decision = result.get("video_tail_decision")
        if decision and decision != action:
            raise ValueError("This video duration warning has already been handled.")
        continued_id = result.get("continuation_job_id")
        if continued_id:
            continued = (
                require_job_access(session, context, continued_id, JobAction.RUN)
                if context is not None
                else session.get(Job, continued_id)
            )
            if continued is None:
                raise ValueError("The continued export is no longer available.")
            if (
                job_ownership(session, continued) != owner
                or continued.kind != previous.kind
                or continued.session_id != previous.session_id
            ):
                raise ValueError("The continued export belongs to another project or session.")
            session.expunge(continued)
            return continued
        result["video_tail_decision"] = action
        if action == "stop":
            previous.result_json = result
            session.flush()
            session.expunge(previous)
            return previous
        payload = deepcopy(previous.payload_json or {})
        payload.setdefault("settings", {})["video_tail_extension_policy"] = "extend"
        snapshot = payload.get("resolved_settings_snapshot")
        if isinstance(snapshot, dict):
            snapshot.setdefault("output", {})["video_tail_extension_policy"] = "extend"
        continued = self.jobs.enqueue_in_session(
            session,
            previous.kind,
            payload,
            session_id=previous.session_id,
            workspace_id=owner.workspace_id,
            project_id=owner.project_id,
            resource_keys=list(previous.resource_keys_json or []),
        )
        result["continuation_job_id"] = continued.id
        previous.result_json = result
        session.flush()
        session.expunge(continued)
        return continued
