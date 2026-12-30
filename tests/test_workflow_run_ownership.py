"""A workflow.continue job owns the generation run it creates."""

from __future__ import annotations

from datetime import timedelta

import pytest

from pandrator.web.db.database import Database
from pandrator.web.db.models import (
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    Job,
    utcnow,
)
from pandrator.web.generation.generation_service import GenerationService
from pandrator.web.generation.workflow_generation_finalization import _record_first_pass_status
from pandrator.web.jobs.jobs import JobQueue, Worker
from pandrator.web.sessions.session_purge import SessionPurgeService
from pandrator.web.sessions.sessions import SessionService
from pandrator.web.settings.workspace_settings import WorkspaceSettingsService
from tests.web_test_support import prepare_web_test_data_root


@pytest.fixture
def ownership(tmp_path):
    paths = prepare_web_test_data_root(tmp_path)
    database = Database(paths.database)
    queue = JobQueue(database)
    record = SessionService(database).create("Workflow ownership", workflow_kind="audiobook")
    with database.session() as session:
        plan = GenerationPlan(session_id=record.id)
        session.add(plan)
        session.flush()
        revision = GenerationPlanRevision(
            plan_id=plan.id, revision_number=1, content_hash="ownership"
        )
        session.add(revision)
        session.flush()
        plan.active_revision_id = revision.id
        revision_id = revision.id
    try:
        yield database, queue, record, revision_id, paths
    finally:
        database.dispose()


def test_the_reaper_fails_a_dead_workflow_runs_generation_and_it_can_be_cancelled_and_deleted(
    ownership,
):
    database, queue, record, revision_id, paths = ownership
    run_ids: list[str] = []

    def handler(payload, _progress, _cancel):
        with database.immediate_session() as session:
            run = GenerationRun(
                session_id=record.id,
                plan_revision_id=revision_id,
                job_id=payload["_job_id"],
                sequence_number=1,
                operation="generate",
                status="running",
                settings_snapshot_json={},
                settings_hash="workflow-run",
            )
            session.add(run)
            session.flush()
            run_ids.append(run.id)
        raise SystemExit("the worker process was killed")

    job = queue.enqueue("workflow.continue", {"session_id": record.id}, session_id=record.id)
    worker = Worker(queue, "killed-workflow-worker", {"workflow.continue": handler})
    with pytest.raises(SystemExit):
        worker.run_once()
    run_id = run_ids[0]
    with database.immediate_session() as session:
        session.get(Job, job.id).lease_expires_at = utcnow() - timedelta(seconds=1)
    queue.list()
    with database.session() as session:
        assert session.get(Job, job.id).status == "failed"
        assert session.get(GenerationRun, run_id).status == "failed"
        assert SessionPurgeService(database, paths)._busy(session, record.id) == []
    generation = GenerationService(database, queue, WorkspaceSettingsService(database))
    assert generation.cancel(run_id)["status"] == "failed"
    with database.session() as session:
        run = session.get(GenerationRun, run_id)
        assert run.status == "failed" and run.cancel_requested is False


def test_starting_the_api_beside_a_healthy_workflow_run_leaves_it_running(ownership):
    database, queue, record, revision_id, _paths = ownership
    job = queue.enqueue("workflow.continue", {"session_id": record.id}, session_id=record.id)
    claimed = queue.claim("live-workflow-worker", lease_seconds=300)
    assert claimed is not None and claimed.id == job.id
    with database.immediate_session() as session:
        run = GenerationRun(
            session_id=record.id,
            plan_revision_id=revision_id,
            job_id=job.id,
            sequence_number=1,
            operation="generate",
            status="running",
            settings_snapshot_json={},
            settings_hash="workflow-run",
        )
        session.add(run)
        session.flush()
        run_id = run.id
    queue.reconcile()
    with database.session() as session:
        assert session.get(Job, job.id).status == "running"
        assert session.get(GenerationRun, run_id).status == "running"


def test_a_lost_workflow_job_finishes_only_the_run_whose_first_pass_ended(ownership):
    database, queue, record, revision_id, _paths = ownership
    job = queue.enqueue("workflow.continue", {"session_id": record.id}, session_id=record.id)
    claimed = queue.claim("lost-workflow-worker", lease_seconds=300)
    assert claimed is not None
    with database.immediate_session() as session:
        runs = [
            GenerationRun(
                session_id=record.id,
                plan_revision_id=revision_id,
                job_id=job.id,
                sequence_number=number,
                operation=operation,
                status="running",
                settings_snapshot_json={},
                settings_hash="workflow-run",
            )
            for number, operation in ((1, "generate"), (2, "regenerate"))
        ]
        session.add_all(runs)
        session.flush()
        root_id, child_id = (run.id for run in runs)
        _record_first_pass_status(session, runs[0], "completed")
    queue.fail(
        job.id,
        "lost-workflow-worker",
        "worker_lease_lost",
        "The worker stopped before this job completed.",
        lease_generation=claimed.lease_generation,
    )
    with database.session() as session:
        assert session.get(GenerationRun, root_id).status == "completed"
        assert session.get(GenerationRun, child_id).status == "failed"
