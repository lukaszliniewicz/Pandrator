"""What can be done with a run after its start: pause, go on, stop, delete."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from pandrator.logic.dubbing.repair_markers import EARLY_REPAIR_MARKER_KEY

from ..access.contracts import ProjectAction
from ..access.generation_resource_policy import (
    require_generation_resource_access,
)
from ..artifacts.output_assembly_lifecycle import mark_output_assemblies_stale
from ..cast import plan_blocks
from ..db.models import (
    Artifact,
    AudioTake,
    GenerationPlanRevision,
    GenerationRun,
    Job,
    OutputAssembly,
    generation_run_takes_table,
    utcnow,
)
from ..jobs.generation_scheduling import (
    enqueue_generation_resume,
    release_interrupted_run,
    revoke_regeneration_batons,
)
from ..jobs.jobs import JobQueue
from .generation_history_reads import GenerationHistoryReader

ACTIVE_JOB_STATUSES = frozenset({"queued", "running", "cancel_requested"})


def _names_any(value: Any, names: set[str]) -> bool:
    """Whether a job payload holds one of these IDs, at any depth."""

    if isinstance(value, str):
        return value in names
    if isinstance(value, dict):
        return any(_names_any(item, names) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_names_any(item, names) for item in value)
    return False


def _job_voiced_every_block(job: Job) -> bool:
    """Whether a finished generation job left no block without audio."""

    result = job.result_json if isinstance(job.result_json, dict) else {}
    return bool(
        job.kind == "generation.run"
        and job.status == "succeeded"
        and (
            result.get("status") == "completed"
            or (result.get("remaining") == 0 and not result.get("failed_segments"))
        )
    )


def _active_timing_repair(session: Session, run: GenerationRun) -> tuple[Job, GenerationRun] | None:
    """Return the active post-run repair job that owns this logical run.

    Repair children carry the repair job on ``job_id`` while their frozen
    snapshot points at the completed root. The root itself keeps its
    original, already succeeded synthesis job. Both must resolve to the
    same repair payload so a pause or cancel can stop the optional pass
    without touching another session or an unrelated root.
    """
    snapshot = run.settings_snapshot_json if isinstance(run.settings_snapshot_json, dict) else {}
    from .repair_continuation import on_active_chain

    parent = snapshot.get(EARLY_REPAIR_MARKER_KEY)
    root_id = parent if isinstance(parent, str) and parent else run.id
    if run.id != root_id and (run.job_id is None or run.source_generation_run_id is None):
        return None
    root = run if run.id == root_id else session.get(GenerationRun, root_id)
    if root is None or root.session_id != run.session_id:
        return None
    # The optional pass is only active for the completed generation it
    # was requested for. After a resume the root is queued/running and a
    # stale cancel_requested repair must never pause the new attempt.
    if root.status != "completed":
        return None
    root_job = session.get(Job, root.job_id) if root.job_id else None
    newer_generation_job = None
    if root_job is not None and root_job.kind == "generation.run":
        root_payload = root_job.payload_json if isinstance(root_job.payload_json, dict) else {}
        if str(root_payload.get("generation_run_id") or "") == str(root.id):
            newer_generation_job = root_job
    candidates = session.scalars(
        select(Job)
        .where(
            Job.session_id == run.session_id,
            Job.kind == "generation.repair-existing",
            Job.status.in_(("queued", "running", "cancel_requested")),
        )
        .order_by(Job.created_at.desc(), Job.id.desc())
    ).all()
    for job in candidates:
        payload = job.payload_json if isinstance(job.payload_json, dict) else {}
        if str(payload.get("generation_run_id") or "") != root_id:
            continue
        if newer_generation_job is not None and job.created_at < newer_generation_job.created_at:
            # A newer generation attempt owns the root now. This repair
            # was superseded by the resume that created it.
            continue
        session_id = payload.get("session_id")
        if session_id is not None and session_id != run.session_id:
            continue
        if (
            run.id != root_id
            and run.job_id != job.id
            and (run.status != "completed" or not on_active_chain(session, root, run.id))
        ):
            # A continuation drives the pass through the completed
            # children its earlier part accepted; those name this pass
            # too. An unfinished child of another job is not its work,
            # and neither is a completed one a later check rejected:
            # the marker and status hold for both, only acceptance puts
            # a child on the active chain.
            continue
        return job, root
    return None


def _running_root_of_accepted_child(session: Session, run: GenerationRun) -> GenerationRun | None:
    """The running root whose generation job continues this child's pass.

    A resumed voiceover continues an interrupted timing repair inside its
    own generation job, while the plan shows the children that pass
    accepted.
    A stop sent to that completed child is meant for the voiceover, so it
    goes to the root, whose job owns the remaining work.
    """

    if run.status != "completed":
        return None
    snapshot = run.settings_snapshot_json if isinstance(run.settings_snapshot_json, dict) else {}
    root_id = snapshot.get(EARLY_REPAIR_MARKER_KEY)
    if not isinstance(root_id, str) or not root_id or root_id == run.id:
        return None
    root = session.get(GenerationRun, root_id)
    if (
        root is None
        or root.session_id != run.session_id
        or root.status not in {"queued", "running", "pausing"}
    ):
        return None
    from .repair_continuation import on_active_chain

    # Only a child the plan still holds is the voiceover; a rejected one
    # is history, and a stop on it must not reach the running root.
    return root if on_active_chain(session, root, run.id) else None


class GenerationRunControl(GenerationHistoryReader):
    """The part of ``GenerationService`` that acts on runs that exist."""

    jobs: JobQueue
    artifacts: Any

    def request_pause(self, run_id: str) -> dict[str, Any]:
        with self.database.immediate_session() as session:
            require_generation_resource_access(session, "run", run_id, ProjectAction.CANCEL_ANY)
            run = session.get(GenerationRun, run_id)
            if run is None:
                raise KeyError(run_id)
            repair = _active_timing_repair(session, run)
            if repair is None:
                run = _running_root_of_accepted_child(session, run) or run
            if repair is not None:
                job, root = repair
                # The optional repair has no resumable progress of its own.
                # Stop its worker, keep the completed audio, and expose the
                # logical root as paused so a normal resume can replay the
                # configured pass instead of leaving ``pausing`` behind.
                if root.status != "paused" or not root.pause_requested:
                    root.pause_requested = True
                    root.cancel_requested = False
                    root.status = "paused"
                    root.updated_at = utcnow()
                revoke_regeneration_batons(session, root.id, root.session_id)
                self.jobs.request_cancel_in_session(session, job.id)
                return {"id": run.id, "job_id": job.id, "status": "paused"}
            if run.status not in {"queued", "running", "pausing", "paused"}:
                raise ValueError(f"Run cannot be paused from {run.status}.")
            run.pause_requested = True
            if run.status != "paused":
                run.status = "pausing"
            run.updated_at = utcnow()
            # An explicit pause wins over a temporary pause requested by a
            # targeted regeneration. Remove the child's durable resume marker
            # so it cannot revive the source run behind the user's back.
            revoke_regeneration_batons(session, run.id, run.session_id)
            return {"id": run.id, "job_id": run.job_id, "status": run.status}

    def resume(self, run_id: str) -> dict[str, Any]:
        with self.database.immediate_session() as session:
            require_generation_resource_access(session, "run", run_id, ProjectAction.RUN)
            run = session.get(GenerationRun, run_id)
            if run is None:
                raise KeyError(run_id)
            if run.status != "paused":
                raise ValueError("Only a paused generation run can be resumed.")
            job = enqueue_generation_resume(session, self.jobs, run)
        return {"id": run_id, "job_id": job.id, "status": "queued"}

    def cancel(self, run_id: str) -> dict[str, Any]:
        with self.database.immediate_session() as session:
            return self.cancel_in_session(session, run_id)

    def cancel_in_session(self, session: Session, run_id: str) -> dict[str, Any]:
        """Request cancellation inside a caller's existing write transaction."""
        require_generation_resource_access(session, "run", run_id, ProjectAction.CANCEL_ANY)
        run = session.get(GenerationRun, run_id)
        if run is None:
            raise KeyError(run_id)
        repair = _active_timing_repair(session, run)
        if repair is not None:
            job, root = repair
            # Canceling the optional pass must not cancel the completed
            # generation it was derived from. A staged child can still show
            # its own immediate stop; the finished root stays completed.
            if run.id != root.id and run.job_id == job.id and run.status != "completed":
                # Only an unfinished child this job staged is stopped; a
                # completed child, accepted by this part or an earlier one,
                # keeps its audio and its status, so the pass stays
                # continuable.
                run.cancel_requested = True
                run.status = "cancel_requested"
                run.updated_at = utcnow()
            if root.status != "completed" or root.pause_requested or root.cancel_requested:
                # The completed source run's audio is always retained. Only
                # its optional post-run repair is being canceled.
                root.pause_requested = False
                root.cancel_requested = False
                root.status = "completed"
                root.updated_at = utcnow()
            self.jobs.request_cancel_in_session(session, job.id)
            return {
                "id": run.id,
                "job_id": job.id,
                "status": root.status if run.id == root.id else run.status,
            }
        owner = _running_root_of_accepted_child(session, run)
        if owner is not None:
            return self.cancel_in_session(session, owner.id)
        if run.status == "completed":
            # The post-run repair already ended or never existed. A completed
            # run has nothing to cancel, and must keep its original job link.
            return {"id": run.id, "job_id": run.job_id, "status": run.status}
        if run.status in {"partial", "failed", "canceled"}:
            # It has already ended; a late click changes nothing.
            return {"id": run.id, "job_id": run.job_id, "status": run.status}
        job_id = run.job_id
        job = session.get(Job, job_id) if job_id else None
        if run.status == "paused" and (job is None or job.status not in ACTIVE_JOB_STATUSES):
            # The job that paused the run has finished, and the queue would
            # read its success as that of the run. Only a pause of the optional
            # pass after the last block left the voiceover whole.
            run.status = (
                "completed" if job is not None and _job_voiced_every_block(job) else "canceled"
            )
            run.pause_requested = False
            run.cancel_requested = False
            run.updated_at = utcnow()
            # The run it paused for its own work goes on now.
            release_interrupted_run(session, self.jobs, run)
            return {"id": run.id, "job_id": run.job_id, "status": run.status}
        run.cancel_requested = True
        run.status = "cancel_requested"
        run.updated_at = utcnow()
        if job is not None and (
            job.session_id != run.session_id or job.kind == "generation.repair-existing"
        ):
            # A stale or crafted link cannot authorize touching another
            # session's job or a repair job whose same-root ownership was
            # already rejected above.
            job = None
        if job_id and job is not None:
            self.jobs.request_cancel_in_session(session, job_id)
        else:
            run.status = "canceled"
            run.cancel_requested = False
            run.updated_at = utcnow()
        return {"id": run.id, "job_id": job_id, "status": run.status}

    @staticmethod
    def _takes_later_revisions_list(session: Session, takes: list[AudioTake]) -> set[str]:
        """The usable takes on blocks that a revision newer than their run's lists."""

        usable = [
            take for take in takes if take.status in ("completed", "stale") and take.artifact_id
        ]
        if not usable:
            return set()
        run_numbers = dict(
            session.execute(
                select(GenerationRun.id, GenerationPlanRevision.revision_number)
                .join(
                    GenerationPlanRevision,
                    GenerationPlanRevision.id == GenerationRun.plan_revision_id,
                )
                .where(GenerationRun.id.in_({take.generation_run_id for take in usable}))
            ).all()
        )
        newest = plan_blocks.newest_listing_numbers(
            session, {take.generation_segment_id for take in usable}
        )
        return {
            take.id
            for take in usable
            if take.generation_run_id in run_numbers
            and newest.get(take.generation_segment_id, -1) > run_numbers[take.generation_run_id]
        }

    @staticmethod
    def _takes_other_runs_list(session: Session, run_ids: list[str]) -> set[str]:
        """The takes these runs produced that a run outside them lists."""

        if not run_ids:
            return set()
        return set(
            session.scalars(
                select(generation_run_takes_table.c.take_id)
                .join(AudioTake, AudioTake.id == generation_run_takes_table.c.take_id)
                .where(
                    AudioTake.generation_run_id.in_(run_ids),
                    generation_run_takes_table.c.run_id.not_in(run_ids),
                )
            )
        )

    @staticmethod
    def _require_no_work_on_runs(
        session: Session,
        session_id: str,
        run_ids: list[str],
        assemblies: list[OutputAssembly],
    ) -> None:
        """Refuse while queued or running work names these runs or their audio."""

        names = {*run_ids, *(assembly.id for assembly in assemblies)}
        assembly_job_ids = {assembly.job_id for assembly in assemblies if assembly.job_id}
        for job in session.scalars(
            select(Job).where(
                Job.session_id == session_id,
                Job.status.in_(ACTIVE_JOB_STATUSES),
            )
        ):
            if job.id in assembly_job_ids or _names_any(job.payload_json, names):
                raise ValueError(
                    "Queued or running work still needs this run. Wait for it to "
                    "finish, or cancel it, before deleting the run."
                )

    @staticmethod
    def _reselect_after_deletion(
        session: Session,
        session_id: str,
        segment_ids: set[str],
        unselected_segment_ids: set[str],
    ) -> None:
        """Select other audio only where the selected take was deleted.

        ``segment_ids`` are the blocks that lost any take and
        ``unselected_segment_ids`` those among them that lost the selected one.
        """

        blocks = plan_blocks.blocks_by_id(session, segment_ids)
        for segment_id in segment_ids:
            replacement = None
            if segment_id in unselected_segment_ids:
                replacement = session.scalar(
                    select(AudioTake)
                    .where(
                        AudioTake.generation_segment_id == segment_id,
                        AudioTake.status == "completed",
                        AudioTake.artifact_id.is_not(None),
                    )
                    .order_by(AudioTake.created_at.desc(), AudioTake.id.desc())
                    .limit(1)
                )
                if replacement is not None:
                    replacement.is_active = True
            block = blocks.get(segment_id)
            if (
                block is not None
                and block.status in {"completed", "stale"}
                and replacement is None
                and session.scalar(
                    select(AudioTake.id)
                    .where(
                        AudioTake.generation_segment_id == segment_id,
                        AudioTake.is_active.is_(True),
                    )
                    .limit(1)
                )
                is None
            ):
                block.status = "ready"
                block.updated_at = utcnow()
        if unselected_segment_ids:
            mark_output_assemblies_stale(session, session_id)

    def delete_run(self, run_id: str) -> dict[str, Any]:
        paths_to_remove: list[Path] = []
        with self.database.immediate_session() as session:
            require_generation_resource_access(session, "run", run_id, ProjectAction.EDIT)
            run = session.get(GenerationRun, run_id)
            if run is None:
                raise KeyError(run_id)
            if run.status in {"queued", "running", "pausing", "cancel_requested"}:
                raise ValueError("Stop or cancel this run before deleting it.")
            current_job = session.get(Job, run.job_id) if run.job_id else None
            if current_job is not None and current_job.status in ACTIVE_JOB_STATUSES:
                raise ValueError("Wait for this run's job to stop before deleting it.")
            grouped_children = []
            if run.output_generation_run_id is None:
                history = self._run_payload(session, run) or {}
                repair_ids = {
                    version["generation_run_id"]
                    for version in (history.get("timing_repair") or {}).get("versions", [])
                }
                output_ids = {run.id, *repair_ids}
                grouped_children = list(
                    session.scalars(
                        select(GenerationRun).where(
                            GenerationRun.session_id == run.session_id,
                            (GenerationRun.id.in_(repair_ids))
                            | (GenerationRun.output_generation_run_id.in_(output_ids)),
                        )
                    ).all()
                )
                active_statuses = {
                    "queued",
                    "running",
                    "pausing",
                    "cancel_requested",
                }
                active_child = next(
                    (
                        child
                        for child in grouped_children
                        if child.status in active_statuses
                        or (
                            child.job_id
                            and (child_job := session.get(Job, child.job_id)) is not None
                            and child_job.status in ACTIVE_JOB_STATUSES
                        )
                    ),
                    None,
                )
                if active_child is not None:
                    raise ValueError(
                        "Stop or cancel grouped regeneration before deleting its output run."
                    )
            run_ids = [run.id, *(child.id for child in grouped_children)]
            takes = list(
                session.scalars(
                    select(AudioTake).where(AudioTake.generation_run_id.in_(run_ids))
                ).all()
            )
            # A revision made after a run lists the blocks it leaves alone,
            # takes and all, so such a take is now that plan's audio too. And a
            # run that keeps a block's audio lists the take that made it, so a
            # take another run lists is that run's audio. Either way it stays,
            # without a run, as the copy a derived revision used to get.
            carried = self._takes_later_revisions_list(session, takes)
            carried |= self._takes_other_runs_list(session, run_ids)
            for take in takes:
                if take.id in carried:
                    take.generation_run_id = None
            carried_artifact_ids = {take.artifact_id for take in takes if take.id in carried}
            takes = [take for take in takes if take.id not in carried]
            assemblies = list(
                session.scalars(
                    select(OutputAssembly).where(OutputAssembly.generation_run_id.in_(run_ids))
                ).all()
            )
            self._require_no_work_on_runs(session, run.session_id, run_ids, assemblies)
            affected_segment_ids = {take.generation_segment_id for take in takes}
            unselected_segment_ids = {
                take.generation_segment_id for take in takes if take.is_active
            }
            artifact_ids = {take.artifact_id for take in takes if take.artifact_id}
            artifact_ids.update(item.artifact_id for item in assemblies if item.artifact_id)
            artifact_ids.difference_update(carried_artifact_ids)
            # Repair versions clone takes and share their audio artifacts. A
            # later independent run may still use one of those same files.
            if artifact_ids:
                shared_take_artifacts = session.scalars(
                    select(AudioTake.artifact_id).where(
                        AudioTake.artifact_id.in_(artifact_ids),
                        (AudioTake.generation_run_id.is_(None))
                        | (AudioTake.generation_run_id.not_in(run_ids)),
                    )
                ).all()
                shared_assembly_artifacts = session.scalars(
                    select(OutputAssembly.artifact_id).where(
                        OutputAssembly.artifact_id.in_(artifact_ids),
                        (OutputAssembly.generation_run_id.is_(None))
                        | (OutputAssembly.generation_run_id.not_in(run_ids)),
                    )
                ).all()
                artifact_ids.difference_update(shared_take_artifacts)
                artifact_ids.difference_update(shared_assembly_artifacts)
            artifacts = (
                list(session.scalars(select(Artifact).where(Artifact.id.in_(artifact_ids))).all())
                if artifact_ids
                else []
            )
            if self.artifacts is not None:
                for artifact in artifacts:
                    try:
                        paths_to_remove.append(
                            self.artifacts.paths.managed_path(artifact.relative_path)
                        )
                    except ValueError:
                        pass
            from ..artifacts.artifacts import ArtifactService

            for artifact in artifacts:
                ArtifactService._mark_descendants_stale(session, artifact.id)
            for assembly in assemblies:
                session.delete(assembly)
            for take in takes:
                session.delete(take)
            session.flush()
            self._reselect_after_deletion(
                session, run.session_id, affected_segment_ids, unselected_segment_ids
            )
            for artifact in artifacts:
                session.delete(artifact)
            child_job_ids = {
                child.job_id
                for child in grouped_children
                if child.job_id and child.job_id != run.job_id
            }
            for job_id in child_job_ids:
                outside_group = session.scalar(
                    select(GenerationRun.id)
                    .where(
                        GenerationRun.job_id == job_id,
                        GenerationRun.id.not_in(run_ids),
                    )
                    .limit(1)
                )
                child_job = session.get(Job, job_id)
                if outside_group is None and child_job is not None:
                    session.delete(child_job)
            # Flush output-owned tasks first so their owners' cascades do not
            # delete the same rows again in an unordered ORM delete batch.
            for child in grouped_children:
                if child.output_generation_run_id:
                    session.delete(child)
            session.flush()
            # Repair lineage uses source links, not the output-owner cascade.
            for child in grouped_children:
                if not child.output_generation_run_id:
                    session.delete(child)
            session.flush()
            session.delete(run)
        for path in paths_to_remove:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        return {"id": run_id, "status": "deleted"}
