"""Whatever a job had made is closed when the job ends, in whichever way it ends."""

from __future__ import annotations

from datetime import timedelta

import pytest

from pandrator.web.db import models as m
from pandrator.web.db.database import Database
from pandrator.web.db.models import utcnow
from pandrator.web.jobs.jobs import JobQueue
from pandrator.web.sessions.sessions import SessionService
from tests.web_test_support import prepare_web_test_data_root

# Closed by ``job_reconciliation`` when the job did not close them itself.
CLOSED = {
    "agent_runs",
    "generation_runs",
    "output_assemblies",
    "source_cleaning_dispatch_runs",
    "training_runs",
}
# These read how the job ended, or have no state of their own that could hang.
READ_FROM_THE_JOB = {
    "exports": "never open: written when the files are there",
    "job_actors": "says who asked for the job",
    "job_events": "the job's history",
    "performance_plans": "a draft that shows its job's state",
    "quick_transcriptions": "shows its job's state",
    "resource_claims": "deleted or ended with the job's lease",
    "sound_variants": "shows its job's state",
    "storage_reservations": "counted only while its job runs",
    "subtitle_evidence": "counts as failed when its job has",
    "usage_events": "what was paid for",
    "workflow_execution_plans": "names the job that it started",
}
SOURCE_CLEANING = {
    "source_content_hash": "0" * 64,
    "source_format": "epub",
    "input_hash": "0" * 64,
}


def test_every_table_that_names_a_job_is_accounted_for():
    """A new one must be closed with its job, or say why it need not be."""
    naming = {
        table.name
        for table in m.Base.metadata.tables.values()
        for column in table.columns
        if column.name == "job_id"
        or any(key.column.table.name == "jobs" for key in column.foreign_keys)
    }
    assert naming == CLOSED | READ_FROM_THE_JOB.keys()


@pytest.fixture
def queue(tmp_path):
    database = Database(prepare_web_test_data_root(tmp_path).database)
    yield JobQueue(database)
    database.engine.dispose()


def make_job(queue, kind, *, max_attempts=1):
    """A project with a queued job of this kind and every record it could own."""
    project_id = SessionService(queue.database).create("Records").id
    with queue.database.immediate_session() as session:
        project = session.get(m.SessionRecord, project_id)
        plan = m.GenerationPlan(session_id=project.id)
        source = m.Artifact(
            workspace_id=session.get(m.Project, project.project_id).workspace_id,
            project_id=project.project_id,
            session_id=project.id,
            kind="document",
            role="source",
            relative_path="sources/book.epub",
        )
        session.add_all([plan, source])
        session.flush()
        revision = m.GenerationPlanRevision(
            plan_id=plan.id, revision_number=1, content_hash="hash-1"
        )
        session.add(revision)
        session.flush()
        run = m.GenerationRun(session_id=project.id, plan_revision_id=revision.id, status="running")
        session.add(run)
        session.flush()
        job = queue.enqueue_in_session(
            session,
            kind,
            {"generation_run_id": run.id},
            session_id=project.id,
            max_attempts=max_attempts,
        )
        run.job_id = job.id
        records = {
            "run": run,
            "assembly": m.OutputAssembly(session_id=project.id, job_id=job.id, status="running"),
            "cleaning": m.SourceCleaningDispatchRun(
                session_id=project.id,
                source_artifact_id=source.id,
                job_id=job.id,
                status="preparing",
                **SOURCE_CLEANING,
            ),
            "agent": m.AgentRun(
                session_id=project.id, job_id=job.id, kind="translation", status="running"
            ),
        }
        session.add_all(records.values())
        session.flush()
        return job.id, {name: (type(item), item.id) for name, item in records.items()}


def states(queue, records):
    with queue.database.session() as session:
        return {name: session.get(model, key).status for name, (model, key) in records.items()}


def die(queue, job_id):
    """The worker is gone, and so is its lease."""
    assert queue.claim("worker").id == job_id
    with queue.database.immediate_session() as session:
        job = session.get(m.Job, job_id)
        job.lease_owner = None
        job.lease_expires_at = utcnow() - timedelta(minutes=10)
    queue.list()


def fail(queue, job_id):
    job = queue.claim("worker")
    queue.fail(job_id, "worker", "broken", "It broke.", lease_generation=job.lease_generation)


def cancel(queue, job_id):
    queue.request_cancel(job_id)


def die_during_an_older_program(queue, job_id):
    """The job was closed, its records were not: a start repairs them."""
    with queue.database.immediate_session() as session:
        session.get(m.Job, job_id).status = "failed"
    queue.reconcile()


FAILED = {"run": "failed", "assembly": "failed", "cleaning": "failed", "agent": "failed"}
CANCELLED = {
    "run": "canceled",
    "assembly": "canceled",
    "cleaning": "cancelled",
    "agent": "interrupted",
}


@pytest.mark.parametrize("kind", ["generation.run", "workflow.continue", "outputs.refresh"])
@pytest.mark.parametrize(("end", "expected"), [(die, FAILED), (fail, FAILED), (cancel, CANCELLED)])
def test_no_record_stays_open_when_its_job_ends(queue, kind, end, expected):
    job_id, records = make_job(queue, kind)
    end(queue, job_id)
    assert states(queue, records) == expected


def test_a_start_closes_what_a_dead_program_left(queue):
    job_id, records = make_job(queue, "generation.run")
    die_during_an_older_program(queue, job_id)
    closed = states(queue, records)
    assert (closed["run"], closed["agent"]) == ("failed", "failed")


def test_a_job_that_is_tried_again_keeps_its_records(queue):
    job_id, records = make_job(queue, "generation.run", max_attempts=2)
    before = states(queue, records)
    die(queue, job_id)
    assert states(queue, records) == before
    assert queue.claim("another worker").id == job_id


def test_a_job_of_another_kind_never_ends_a_recording(queue):
    job_id, records = make_job(queue, "export.create")
    fail(queue, job_id)
    assert states(queue, records) == FAILED | {"run": "running"}
