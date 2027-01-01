"""Whether a finished voiceover may be fitted to its film again, and the order for it."""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from pandrator.logic.dubbing.repair_markers import EARLY_REPAIR_MARKER_KEY, REGROUP_MARKER_KEY

from ..access.contracts import ProjectAction
from ..access.generation_resource_policy import (
    require_generation_resource_access,
)
from ..db.database import Database
from ..db.models import (
    GenerationPlan,
    GenerationRun,
    Job,
    SessionRecord,
)
from ..jobs.generation_scheduling import (
    generation_resource_keys,
)
from ..jobs.jobs import JobQueue
from ..settings.workspace_settings import WorkspaceSettingsService


def _second_pass_refusal(
    session: Session, run: GenerationRun, plan: GenerationPlan | None
) -> str | None:
    """Why the result of a second pass cannot be repaired, and what to use instead."""

    snapshot = run.settings_snapshot_json or {}
    root_id = snapshot.get(EARLY_REPAIR_MARKER_KEY) or snapshot.get(REGROUP_MARKER_KEY)
    if not root_id:
        return None
    # The optional second pass is intentionally single-pass: a staged child must
    # not start another automatic repair or regroup cycle.
    root = session.get(GenerationRun, str(root_id))
    if root is None or root.session_id != run.session_id:
        return "This voiceover is the result of a second pass, which runs once."
    name = f"{_run_name(session, root)} (ID {root.id})"
    if plan is not None and plan.active_revision_id == root.plan_revision_id:
        return (
            f"This is an attempt of a timing repair, not a voiceover. Ask for the repair of {name}."
        )
    return (
        f"This voiceover already has its second pass, made from {name}, and that runs once. "
        "Use this voiceover as it is; for another timing repair, voice the speech plan again "
        "and repair that run."
    )


def _run_name(session: Session, run: GenerationRun) -> str:
    """The number the history shows for a run that is not itself a second pass."""

    snapshot = GenerationRun.settings_snapshot_json
    number = session.scalar(
        select(func.count())
        .select_from(GenerationRun)
        .where(
            GenerationRun.session_id == run.session_id,
            GenerationRun.output_generation_run_id.is_(None),
            GenerationRun.sequence_number <= run.sequence_number,
            snapshot[EARLY_REPAIR_MARKER_KEY].as_string().is_(None),
            snapshot[REGROUP_MARKER_KEY].as_string().is_(None),
        )
    )
    return f"run {number}"


class TimingRepairService:
    """Orders another pass over the timing of a finished run."""

    def __init__(
        self,
        database: Database,
        jobs: JobQueue,
        settings: WorkspaceSettingsService,
        artifacts=None,
    ):
        self.database = database
        self.jobs = jobs
        self.settings = settings
        self.artifacts = artifacts

    def request(self, run_id: str, *, preview: bool = False) -> dict[str, Any]:
        """Queue or preview a timing-only pass for a completed voiceover."""
        with self.database.immediate_session() as session:
            return self.request_in_session(session, run_id, preview=preview)

    def request_in_session(
        self, session: Session, run_id: str, *, preview: bool = False
    ) -> dict[str, Any]:
        from ..generation.repair_continuation import (
            continuation_refusal,
            interrupted_repair_pass,
            repair_root_refusal,
        )
        from ..settings.settings_policy import repair_thresholds

        require_generation_resource_access(session, "run", run_id, ProjectAction.RUN)
        run = session.get(GenerationRun, run_id)
        if run is None:
            raise KeyError(run_id)
        plan = session.scalar(
            select(GenerationPlan).where(GenerationPlan.session_id == run.session_id)
        )
        source = session.get(SessionRecord, run.session_id)
        # A pass that accepted a repair and then stopped is the same pass
        # picked up: it is admitted on that evidence, names its own root and
        # keeps the thresholds the first part froze. Without one, every check
        # below is exactly the single-pass admission it was.
        continuation = interrupted_repair_pass(session, run_id)
        repair_target_id = continuation.root_id if continuation is not None else run_id
        if continuation is not None:
            root = session.get(GenerationRun, continuation.root_id)
            active = session.get(GenerationRun, continuation.active_run_id)
            if (
                source is None
                or source.workflow_kind != "voiceover"
                or root is None
                or active is None
            ):
                raise ValueError(
                    "Timing repair requires a completed voiceover on its active speech plan."
                )
            # The root-job rule concerns only the repair job, so it is
            # applied after the preview branch, which queues no repair.
            refusal = continuation_refusal(session, root, check_root_job=False)
            if refusal is not None:
                raise ValueError(refusal)
            if active.audio_version_json is not None:
                raise ValueError(
                    "Timing repair requires a completed voiceover on its active speech plan."
                )
        else:
            refusal = _second_pass_refusal(session, run, plan)
            if refusal is not None:
                raise ValueError(refusal)
        if continuation is None and (
            plan is None
            or source is None
            or source.workflow_kind != "voiceover"
            or run.status != "completed"
            or plan.active_revision_id != run.plan_revision_id
            or run.audio_version_json is not None
        ):
            raise ValueError(
                "Timing repair requires a completed voiceover on its active speech plan."
            )
        snapshot = dict(run.settings_snapshot_json or {})
        # The automatic pass skips casting and performance voiceovers
        # (``select_second_pass``): a repair replaces blocks, and the speaker
        # plan is reviewed block by block. The explicit request follows the
        # same rule, for the preview too, so it never offers a repair that
        # would activate a revision without its speaker plan.
        from ..plans.generation_performance_snapshot import performance_runtime_settings

        directed = performance_runtime_settings(snapshot)
        if continuation is None and (
            directed.get("performance_enabled") or directed.get("casting_enabled")
        ):
            raise ValueError(
                "Timing repair is not available for a voiceover generated with "
                "casting or performance directions. A repair replaces speech "
                "blocks, and the speaker plan is reviewed block by block. Split "
                "the affected blocks in the speech plan, review the speaker "
                "plan, and regenerate them instead."
            )
        if continuation is not None:
            # The first part's thresholds decide what the rest of the pass
            # considers a candidate, so the continuation inherits them.
            thresholds = continuation.thresholds
        else:
            # An explicit request is a separate decision from the run's frozen
            # automatic-pass flag: it uses the thresholds resolved right now, so
            # a finished voiceover can be repaired without re-synthesising it.
            resolved, _settings_hash = self.settings.resolve_in_session(
                session, run.session_id, ["tts"]
            )
            thresholds = repair_thresholds(resolved.get("tts") or {})
        if preview:
            # Measuring 480 blocks costs about a minute of placement work, so
            # the preview is a CPU-only job rather than an HTTP response.
            if self.artifacts is None:
                raise ValueError("Timing repair preview requires managed audio access.")
            for previous in session.scalars(
                select(Job)
                .where(
                    Job.session_id == run.session_id,
                    Job.kind == "generation.repair-preview",
                    Job.status.in_(("queued", "running")),
                )
                .order_by(Job.created_at.desc())
            ).all():
                previous_payload = previous.payload_json or {}
                if previous_payload.get("generation_run_id") != repair_target_id:
                    continue
                # The preview reports the thresholds in force, so a queued job
                # measured with other thresholds cannot answer this request.
                if previous_payload.get("repair_thresholds") != thresholds:
                    continue
                return {
                    "job_id": previous.id,
                    "generation_run_id": run_id,
                    "session_id": run.session_id,
                    "status": previous.status,
                    "reused_job": True,
                }
            payload: dict[str, Any] = {
                "session_id": run.session_id,
                "generation_run_id": repair_target_id,
            }
            if thresholds is not None:
                payload["repair_thresholds"] = thresholds
            job = self.jobs.enqueue_in_session(
                session,
                "generation.repair-preview",
                payload,
                session_id=run.session_id,
                resource_keys=[f"session:{run.session_id}"],
            )
            return {
                "job_id": job.id,
                "generation_run_id": run_id,
                "session_id": run.session_id,
                "status": job.status,
                "reused_job": False,
            }

        # The preview only measures; a repair job must be one the execution
        # policy will run, or it would only fail at dispatch.
        root_run = session.get(GenerationRun, repair_target_id)
        refusal = repair_root_refusal(session, root_run) if root_run is not None else None
        if refusal is not None:
            raise ValueError(refusal)
        # The exact immutable root can only be checked once successfully.
        # A canceled or failed job can be retried using a fresh job; an active
        # one is returned rather than racing another synthesis pass. A
        # successful fail-closed skip is also retryable: it inspected no
        # speech block, so it must not suppress a later explicit request.
        existing_jobs = session.scalars(
            select(Job)
            .where(
                Job.session_id == run.session_id,
                Job.kind == "generation.repair-existing",
                Job.status.in_(("queued", "running", "cancel_requested", "succeeded")),
            )
            .order_by(Job.created_at.desc())
        ).all()
        for previous in existing_jobs:
            payload = previous.payload_json or {}
            if payload.get("generation_run_id") != repair_target_id:
                continue
            if previous.status == "cancel_requested":
                # The prior optional pass is still acknowledging cancellation.
                # Reusing it would promise work it will never run, while
                # enqueueing now would race its worker. Start a fresh attempt
                # only after the cancellation becomes terminal.
                raise ValueError("A timing repair for this generation is still stopping.")
            result = previous.result_json if isinstance(previous.result_json, dict) else {}
            if previous.status == "succeeded" and not (
                int(result.get("repair_checked_blocks") or 0) > 0
                or int(result.get("repaired_blocks") or 0) > 0
            ):
                # A completed pass with zero inspected blocks is a fail-closed
                # skip, not proof that this run has nothing to repair.
                continue
            rejections = result.get("repair_rejection_reasons")
            rejection_keys = set(rejections) if isinstance(rejections, dict) else set()
            if (
                previous.status == "succeeded"
                and "generation_failed" in rejection_keys
                and not int(result.get("repaired_blocks") or 0)
            ):
                # A passage was not voiced and nothing changed: asking again is
                # how a person tries it once more.
                continue
            if previous.status == "succeeded" and (
                result.get("repair_completed") is False
                or bool(result.get("repair_inspection_failed"))
                or bool(rejection_keys & {"timing_inspection_failed", "generation_stopped"})
            ):
                # A stop or a failed timing inspection can leave some blocks
                # checked without proving the rest are unaffected, so this
                # receipt is not a completed pass. Older receipts predate
                # repair_completed and are recognised by the stop reason.
                # If an earlier repair was already applied, the active-plan
                # validation above rejects a retry against the stale root and
                # the applied child is terminal for this single-pass flow, so
                # no duplicate repair is queued. If nothing was applied, this
                # root is still current and a fresh job is safe.
                continue
            return {
                "job_id": previous.id,
                "generation_run_id": run_id,
                "session_id": run.session_id,
                "status": previous.status,
                "reused_job": True,
            }
        repair_payload: dict[str, Any] = {
            "session_id": run.session_id,
            "generation_run_id": repair_target_id,
        }
        if thresholds is not None:
            # A continuation of the automatic pass keeps using the thresholds
            # frozen with the run, so its payload carries none.
            repair_payload["repair_thresholds"] = thresholds
        job = self.jobs.enqueue_in_session(
            session,
            "generation.repair-existing",
            repair_payload,
            session_id=run.session_id,
            resource_keys=generation_resource_keys(run.session_id, snapshot),
        )
        return {
            "job_id": job.id,
            "generation_run_id": run_id,
            "session_id": run.session_id,
            "status": job.status,
            "reused_job": False,
        }
