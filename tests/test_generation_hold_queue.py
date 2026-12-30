"""A held or stopped replacement never blocks the queue or strands its parent."""

from __future__ import annotations

import logging
import time
from datetime import timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import select, text

from pandrator.web.db import models as m
from pandrator.web.db.database import Database
from pandrator.web.db.models import GenerationRun, Job, SessionRecord, utcnow
from pandrator.web.jobs.generation_scheduling import regeneration_baton_descendants
from pandrator.web.jobs.jobs import WORKER_LEASE_SECONDS, JobQueue, Worker
from pandrator.web.jobs.review_holds import create_hold, release_hold
from pandrator.web.projects.models import Project
from pandrator.web.sessions.sessions import SessionService
from tests.web_test_support import prepare_web_test_data_root


def _required(model, **kwargs):
    for column in model.__table__.columns:
        if (
            column.foreign_keys
            or column.nullable
            or column.default is not None
            or column.server_default is not None
            or column.primary_key
            or column.name in kwargs
        ):
            continue
        kwargs[column.name] = (
            {} if "JSON" in str(column.type) else 0 if "INT" in str(column.type) else "x"
        )
    return model(**kwargs)


@pytest.fixture
def held_replacement(tmp_path):
    """A paused parent, its queued replacement under a real hold, and another project's job."""

    logging.disable(logging.CRITICAL)
    paths = prepare_web_test_data_root(tmp_path)
    database = Database(paths.database)
    queue = JobQueue(database)
    sessions = SessionService(database)
    try:
        with database.session() as session:
            source_session = sessions.create("source", workflow_kind="voiceover")
            sessions.create("branch", workflow_kind="voiceover")
            other = sessions.create("unrelated", workflow_kind="audiobook")
            project_id = session.get(SessionRecord, source_session.id).project_id
            project = session.get(Project, project_id)
            own = {"workspace_id": project.workspace_id, "project_id": project.id}
            session.add(
                m.SessionRecord(
                    name="translation branch",
                    workflow_kind="voiceover",
                    project_id=project.id,
                )
            )
            session.flush()
            branch_record = session.scalars(
                select(m.SessionRecord).where(m.SessionRecord.name == "translation branch")
            ).one()
            artifact = m.Artifact(
                **own,
                session_id=source_session.id,
                kind="srt",
                role="transcription",
                relative_path="a.srt",
            )
            session.add(artifact)
            session.flush()
            translation = _required(
                m.TranslationProject,
                project_root_id=project.id,
                source_session_id=source_session.id,
                checkpoint_artifact_id=artifact.id,
            )
            session.add(translation)
            session.flush()
            translation_branch = _required(
                m.TranslationProjectBranch,
                project_id=translation.id,
                session_id=branch_record.id,
                source_checkpoint_artifact_id=artifact.id,
                target_language="pl",
            )
            session.add(translation_branch)
            session.flush()
            plan = m.GenerationPlan(session_id=branch_record.id)
            session.add(plan)
            session.flush()
            revision = m.GenerationPlanRevision(
                plan_id=plan.id, revision_number=1, content_hash="h"
            )
            session.add(revision)
            session.flush()
            parent = m.GenerationRun(
                session_id=branch_record.id,
                plan_revision_id=revision.id,
                sequence_number=1,
                status="paused",
                pause_requested=True,
            )
            session.add(parent)
            session.flush()
            child = m.GenerationRun(
                session_id=branch_record.id,
                plan_revision_id=revision.id,
                sequence_number=2,
                status="queued",
                operation="regenerate",
                source_generation_run_id=parent.id,
                resume_source_on_completion=True,
            )
            session.add(child)
            session.flush()
            parent_id, child_id, branch_id = parent.id, child.id, translation_branch.id
            other_id = other.id
        job = queue.enqueue(
            "generation.run", {"generation_run_id": child_id}, session_id=branch_record.id
        )
        with database.session() as session:
            session.get(GenerationRun, child_id).job_id = job.id
            second_child = m.GenerationRun(
                session_id=branch_record.id,
                plan_revision_id=revision.id,
                sequence_number=3,
                status="queued",
                operation="regenerate",
                source_generation_run_id=parent_id,
                resume_source_on_completion=True,
            )
            session.add(second_child)
            session.flush()
            second_child_id = second_child.id
        queued_replacement = queue.enqueue(
            "generation.run",
            {"generation_run_id": second_child_id},
            session_id=branch_record.id,
        )
        with database.session() as session:
            session.get(GenerationRun, second_child_id).job_id = queued_replacement.id
        later = queue.enqueue("noop", {}, session_id=other_id)
        with database.session() as session:
            hold = create_hold(
                session,
                branch_id,
                holder="agent",
                ref="r",
                label="checking",
                expires_at=None,
                attribution={},
                request_key="k",
            )
            hold_id = hold.id
        yield {
            "database": database,
            "queue": queue,
            "job": job.id,
            "queued_replacement": queued_replacement.id,
            "later": later.id,
            "parent": parent_id,
            "child": child_id,
            "hold": hold_id,
        }
    finally:
        logging.disable(logging.NOTSET)
        database.dispose()


def test_held_replacement_does_not_poison_the_queue(held_replacement):
    case = held_replacement
    database, queue = case["database"], case["queue"]
    # Cancellation of a queued replacement from the API process works even
    # while the hold is live; no inline release rolls the cancellation back.
    canceled = queue.request_cancel(case["queued_replacement"])
    assert canceled.status == "canceled"
    worker = Worker(queue, "w", {"noop": lambda *_: {"ran": True}, "generation.run": lambda *_: {}})
    for _ in range(3):
        worker.run_once()
    with database.session() as session:
        replacement = session.get(Job, case["job"])
        later = session.get(Job, case["later"])
        child = session.get(GenerationRun, case["child"])
        parent = session.get(GenerationRun, case["parent"])
        assert (replacement.status, replacement.error_code) == (
            "failed",
            "review_hold_active",
        )
        assert (later.status, later.result_json) == ("succeeded", {"ran": True})
        # The baton stays on the finished run until the release can succeed.
        assert child.resume_source_on_completion is True
        assert parent.status == "paused"
    with database.session() as session:
        release_hold(
            session,
            session.get(m.TranslationBranchHold, case["hold"]),
            expected_revision=1,
            note="done",
            attribution={},
        )
    real_monotonic = time.monotonic
    with patch("pandrator.web.jobs.jobs.time.monotonic", lambda: real_monotonic() + 3600):
        assert worker.run_once()
    with database.session() as session:
        child = session.get(GenerationRun, case["child"])
        parent = session.get(GenerationRun, case["parent"])
        resume_job = session.get(Job, parent.job_id)
        assert child.resume_source_on_completion is False
        assert parent.status in {"queued", "completed"}
        assert (resume_job.payload_json or {}).get("operation") == "resume"


@pytest.mark.parametrize(
    "ending", ["done", "failed", "cancel_from_page", "cancel_from_api", "worker_killed"]
)
def test_every_way_a_replacement_can_end_releases_the_parent(tmp_path, ending):
    paths = prepare_web_test_data_root(tmp_path)
    database = Database(paths.database)
    queue = JobQueue(database)
    sessions = SessionService(database)
    try:
        record = sessions.create("branch", workflow_kind="audiobook")
        with database.session() as session:
            plan = m.GenerationPlan(session_id=record.id)
            session.add(plan)
            session.flush()
            revision = m.GenerationPlanRevision(
                plan_id=plan.id, revision_number=1, content_hash="h"
            )
            session.add(revision)
            session.flush()
            parent = m.GenerationRun(
                session_id=record.id,
                plan_revision_id=revision.id,
                sequence_number=1,
                status="paused",
                pause_requested=True,
            )
            session.add(parent)
            session.flush()
            child = m.GenerationRun(
                session_id=record.id,
                plan_revision_id=revision.id,
                sequence_number=2,
                status="queued",
                operation="regenerate",
                source_generation_run_id=parent.id,
                resume_source_on_completion=True,
            )
            session.add(child)
            session.flush()
            parent_id, child_id = parent.id, child.id
        job = queue.enqueue("generation.run", {"generation_run_id": child_id}, session_id=record.id)
        with database.session() as session:
            session.get(GenerationRun, child_id).job_id = job.id

        def succeed(_payload, _progress, _cancel):
            return {"generated": 1}

        def fail(_payload, _progress, _cancel):
            raise RuntimeError("replacement failed")

        def wait(_payload, _progress, cancel):
            cancel.wait(10)
            return {}

        handler = {
            "done": succeed,
            "failed": fail,
            "cancel_from_page": wait,
            "cancel_from_api": succeed,
            "worker_killed": succeed,
        }[ending]
        worker = Worker(queue, "w", {"generation.run": handler})
        if ending == "cancel_from_api":
            # A cancel committed by the API process before any worker claims.
            queue.request_cancel(job.id)
            assert queue.claim("w", kinds={"__none__"}) is None
        elif ending == "worker_killed":
            claimed = queue.claim("w")
            assert claimed is not None and claimed.id == job.id
            with database.immediate_session() as session:
                stored = session.get(Job, job.id)
                stored.lease_owner = "dead-worker"
                stored.lease_expires_at = utcnow() + timedelta(seconds=WORKER_LEASE_SECONDS - 40)
            queue.reconcile()
        elif ending == "cancel_from_page":
            claimed = queue.claim("w")
            assert claimed is not None and claimed.id == job.id
            queue.request_cancel(job.id)
            worker._run_claimed(claimed, handler, claimed.lease_generation)
        else:
            worker.run_once()
        if ending in {"done", "failed", "cancel_from_page"}:
            # No terminal transition releases the parent in its own transaction.
            with database.session() as session:
                assert session.get(GenerationRun, child_id).resume_source_on_completion
                assert session.get(GenerationRun, parent_id).status == "paused"
        # The worker's next claim releases the paused parent from the database.
        queue.reconcile()

        with database.session() as session:
            child_run = session.get(GenerationRun, child_id)
            parent_run = session.get(GenerationRun, parent_id)
            assert child_run.resume_source_on_completion is False
            assert parent_run.status == "queued"
            assert (session.get(Job, parent_run.job_id).payload_json or {}).get(
                "operation"
            ) == "resume"
    finally:
        database.dispose()


def test_requeued_job_shows_its_new_progress(tmp_path):
    paths = prepare_web_test_data_root(tmp_path)
    database = Database(paths.database)
    queue = JobQueue(database)
    try:
        job = queue.enqueue("noop", max_attempts=3)
        claimed = queue.claim("worker")
        assert claimed is not None
        assert queue.heartbeat(
            job.id,
            "worker",
            lease_generation=claimed.lease_generation,
            progress=0.6,
            detail="sixty percent",
        )
        assert queue.defer_for_storage(
            job.id,
            "worker",
            lease_generation=claimed.lease_generation,
            detail="waiting for space",
            retry_delay_seconds=1.0,
        )
        with database.immediate_session() as session:
            session.get(Job, job.id).available_at = None
        next_claim = queue.claim("worker")
        assert next_claim is not None and next_claim.lease_generation == 2
        assert queue.heartbeat(
            job.id,
            "worker",
            lease_generation=next_claim.lease_generation,
            progress=0.05,
            detail="five percent",
        )
        stored = queue.get(job.id)
        assert stored.progress == pytest.approx(0.05)
        assert stored.progress_detail == "five percent"
    finally:
        database.dispose()


def test_baton_query_is_scoped_to_its_session(tmp_path):
    paths = prepare_web_test_data_root(tmp_path)
    database = Database(paths.database)
    sessions = SessionService(database)
    try:
        first = sessions.create("first")
        other = sessions.create("other")
        with database.session() as session:
            plan = m.GenerationPlan(session_id=first.id)
            session.add(plan)
            session.flush()
            revision = m.GenerationPlanRevision(
                plan_id=plan.id, revision_number=1, content_hash="h"
            )
            session.add(revision)
            session.flush()
            root = m.GenerationRun(
                session_id=first.id, plan_revision_id=revision.id, sequence_number=1
            )
            session.add(root)
            session.flush()
            child = m.GenerationRun(
                session_id=first.id,
                plan_revision_id=revision.id,
                sequence_number=2,
                operation="regenerate",
                source_generation_run_id=root.id,
                resume_source_on_completion=True,
            )
            foreign = m.GenerationRun(
                session_id=other.id,
                plan_revision_id=revision.id,
                sequence_number=1,
                operation="regenerate",
                settings_snapshot_json={"interrupted_generation_run_id": root.id},
                resume_source_on_completion=True,
            )
            session.add_all([child, foreign])
            session.flush()
            plan = session.execute(
                text(
                    "EXPLAIN QUERY PLAN SELECT generation_runs.id FROM generation_runs "
                    "WHERE generation_runs.session_id = :sid AND "
                    "generation_runs.source_generation_run_id IN (:parent) "
                    "AND generation_runs.operation = 'regenerate'"
                ),
                {"sid": first.id, "parent": root.id},
            ).all()
            assert any("SEARCH generation_runs" in row[3] for row in plan)
            batons = regeneration_baton_descendants(session, root.id, first.id)
        assert [baton.id for baton in batons] == [child.id]
    finally:
        database.dispose()
