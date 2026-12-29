"""HTTP admission and idempotency checks for finished-run timing repair."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select

from pandrator.web.models import (
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    GenerationSegment,
    Job,
    utcnow,
)
from pandrator.web.projects.models import Project
from pandrator.web.repair_continuation import interrupted_repair_pass
from tests.test_evidence_access_routes import body
from tests.test_generation_workspace_access import project
from tests.test_google_design_workspace_http import case as case  # noqa: F401
from tests.test_google_design_workspace_http import design as design  # noqa: F401
from tests.test_google_design_workspace_http import no_network as no_network  # noqa: F401


def _ready(design):
    p = project(design)
    with design.case.database.immediate_session() as session:
        run = session.get(GenerationRun, p.run_id)
        run.settings_snapshot_json = {
            "tts": {
                **run.settings_snapshot_json["tts"],
                "speech_block_generation_mode": "passage",
                "speech_block_early_repair_enabled": True,
                "tts_context_mode": "both",
                "performance_context_before": 1,
                "performance_context_after": 1,
            }
        }
    return p


def _install_completed_root_job(design, p) -> str:
    with design.case.database.immediate_session() as session:
        project_row = session.get(Project, p.source["project_id"])
        job = Job(
            workspace_id=project_row.workspace_id,
            project_id=p.source["project_id"],
            session_id=p.source["id"],
            kind="generation.run",
            status="succeeded",
            payload_json={
                "generation_run_id": p.run_id,
                "operation": "generate",
                "segment_ids": [],
            },
            result_json={
                "repaired_blocks": 0,
                "repair_checked_blocks": 2,
                "repair_rejection_reasons": {},
            },
            progress=1.0,
            attempts=1,
        )
        session.add(job)
        session.flush()
        session.get(GenerationRun, p.run_id).job_id = job.id
        return job.id


def _claim(design, job_id: str):
    claimed = design.services.jobs.claim(
        "repair-http-worker", lease_seconds=300
    )
    assert claimed is not None and claimed.id == job_id
    return claimed


def _add_repair_child(design, p, job_id: str, *, status: str) -> str:
    with design.case.database.immediate_session() as session:
        root = session.get(GenerationRun, p.run_id)
        sequence_number = int(
            session.scalar(
                select(func.max(GenerationRun.sequence_number)).where(
                    GenerationRun.session_id == root.session_id
                )
            )
            or 0
        ) + 1
        child = GenerationRun(
            session_id=root.session_id,
            plan_revision_id=root.plan_revision_id,
            source_generation_run_id=root.id,
            job_id=job_id,
            sequence_number=sequence_number,
            operation="generate",
            status=status,
            settings_snapshot_json={"early_repair_parent_run_id": root.id},
        )
        session.add(child)
        session.flush()
        return child.id


def _mark_repair_revision_applied(design, p) -> None:
    with design.case.database.immediate_session() as session:
        root = session.get(GenerationRun, p.run_id)
        revision = session.get(GenerationPlanRevision, root.plan_revision_id)
        revision.operation_json = {
            "reason": "early_timing_repair",
            "source_generation_run_id": root.id,
            "repair_status": "applied",
        }


def test_workflow_continuation_receipt_reaches_the_run_summary(design):
    """A workflow job nests the pass counters; the run summary must find them."""

    p = _ready(design)
    with design.case.database.immediate_session() as session:
        project_row = session.get(Project, p.source["project_id"])
        job = Job(
            workspace_id=project_row.workspace_id,
            project_id=p.source["project_id"],
            session_id=p.source["id"],
            kind="workflow.continue",
            status="succeeded",
            payload_json={"session_id": p.source["id"], "target_stage": "export"},
            result_json={
                "artifacts": [
                    {
                        "stage": "generate_audio",
                        "generation_run_id": p.run_id,
                        "repair_checked_blocks": 477,
                        "repair_candidate_blocks": 22,
                        "repair_attempted_blocks": 22,
                        "repaired_blocks": 3,
                        "repair_completed": True,
                        "repair_rejection_reasons": {
                            "context_neighbour_added_duration": 19
                        },
                        "repair_effect": {
                            "late_cues_before": 22,
                            "late_cues_after": 19,
                            "worst_lag_ms_before": 5700,
                            "worst_lag_ms_after": 3900,
                            "blocks": 3,
                        },
                    },
                    {"stage": "export", "artifact_id": "export-artifact"},
                ],
                "target_stage": "export",
            },
            progress=1.0,
            attempts=1,
        )
        session.add(job)
        session.flush()
        session.get(GenerationRun, p.run_id).job_id = job.id

    detail = body(design.users.owner.get(f"/api/v1/generation-runs/{p.run_id}"), 200)
    repair = detail["timing_repair"]
    # The summary must carry the counters its own job result reports.
    assert repair["checked_count"] == 477
    assert repair["candidate_count"] == 22
    assert repair["attempted_count"] == 22
    assert repair["pass_completed"] is True
    assert repair["status"] == "partial"
    assert repair["repair_rejection_reasons"] == {
        "context_neighbour_added_duration": 19
    }
    # The late-cue evidence travels with the same counters.
    assert repair["effect"] == {
        "late_cues_before": 22,
        "late_cues_after": 19,
        "worst_lag_ms_before": 5700,
        "worst_lag_ms_after": 3900,
        "blocks": 3,
    }


def test_timing_repair_preview_queues_a_cpu_only_job(design):
    """The preview is a job: measuring every block outlives an MCP call."""

    p = _ready(design)
    url = f"/api/v1/generation-runs/{p.run_id}/repair-timing"
    created = body(
        design.users.owner.post(url, json={"preview": True}, headers=design.users.oh),
        202,
    )
    assert created["generation_run_id"] == p.run_id
    assert created["status"] == "queued"
    assert created["reused_job"] is False
    with design.case.database.snapshot_session() as session:
        job = session.get(Job, created["job_id"])
        assert job is not None and job.kind == "generation.repair-preview"
        assert job.payload_json == {
            "session_id": p.source["id"],
            "generation_run_id": p.run_id,
            "repair_thresholds": {
                "min_shortfall_ms": 1000,
                "min_shortfall_percent": 20,
                "min_advance_ms": 1000,
                "min_child_span_ms": 1000,
            },
        }
        # CPU only: the session serialises it, but no TTS service is claimed.
        assert job.resource_keys_json == [f"session:{p.source['id']}"]
    reused = body(
        design.users.owner.post(url, json={"preview": True}, headers=design.users.oh),
        200,
    )
    assert reused["job_id"] == created["job_id"]
    assert reused["reused_job"] is True
    with design.case.database.snapshot_session() as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(Job)
                .where(
                    Job.session_id == p.source["id"],
                    Job.kind == "generation.repair-preview",
                )
            )
            == 1
        )


def _interrupt_repair_pass(design, p, *, thresholds=None) -> dict:
    """Leave the root with an applied repair child as the active revision.

    This is the row state a repair pass leaves behind when it stops after an
    acceptance, written directly so the admission route is tested without a
    synthesis pass.
    """

    with design.case.database.immediate_session() as session:
        root = session.get(GenerationRun, p.run_id)
        plan = session.scalar(
            select(GenerationPlan).where(GenerationPlan.session_id == root.session_id)
        )
        base = session.get(GenerationPlanRevision, plan.active_revision_id)
        number = int(
            session.scalar(
                select(func.max(GenerationPlanRevision.revision_number)).where(
                    GenerationPlanRevision.plan_id == base.plan_id
                )
            )
            or 0
        ) + 1
        accepted = GenerationPlanRevision(
            plan_id=base.plan_id,
            parent_revision_id=base.id,
            source_revision_id=base.source_revision_id,
            revision_number=number,
            settings_json={},
            content_hash="interrupted-repair",
            operation_json={
                "action": "split",
                "reason": "early_timing_repair",
                "source_generation_run_id": root.id,
                "repair_status": "applied",
                "source_block_ordinal": 0,
            },
        )
        session.add(accepted)
        session.flush()
        plan.active_revision_id = accepted.id
        project_row = session.get(Project, p.source["project_id"])
        payload = {"session_id": p.source["id"], "generation_run_id": p.run_id}
        if thresholds is not None:
            payload["repair_thresholds"] = thresholds
        interrupted = Job(
            workspace_id=project_row.workspace_id,
            project_id=p.source["project_id"],
            session_id=p.source["id"],
            kind="generation.repair-existing",
            status="failed",
            payload_json=payload,
            error_code="worker_lease_lost",
            attempts=1,
        )
        session.add(interrupted)
        session.flush()
        sequence_number = int(
            session.scalar(
                select(func.max(GenerationRun.sequence_number)).where(
                    GenerationRun.session_id == root.session_id
                )
            )
            or 0
        ) + 1
        child = GenerationRun(
            session_id=root.session_id,
            plan_revision_id=accepted.id,
            source_generation_run_id=root.id,
            job_id=interrupted.id,
            sequence_number=sequence_number,
            operation="generate",
            status="completed",
            settings_snapshot_json={"early_repair_parent_run_id": root.id},
        )
        session.add(child)
        session.flush()
        return {
            "revision_id": accepted.id,
            "child_id": child.id,
            "job_id": interrupted.id,
        }


def _stage_attempt(
    design, p, *, ordinal: int, status: str, reason: str | None = None
) -> None:
    """Add one later staged repair attempt with the given outcome."""

    with design.case.database.immediate_session() as session:
        root = session.get(GenerationRun, p.run_id)
        plan = session.scalar(
            select(GenerationPlan).where(GenerationPlan.session_id == root.session_id)
        )
        base = session.get(GenerationPlanRevision, root.plan_revision_id)
        number = int(
            session.scalar(
                select(func.max(GenerationPlanRevision.revision_number)).where(
                    GenerationPlanRevision.plan_id == plan.id
                )
            )
            or 0
        ) + 1
        session.add(
            GenerationPlanRevision(
                plan_id=plan.id,
                parent_revision_id=base.id,
                source_revision_id=base.source_revision_id,
                revision_number=number,
                settings_json={},
                content_hash=f"attempt-{number}",
                operation_json={
                    "action": "split",
                    "reason": "early_timing_repair",
                    "source_generation_run_id": root.id,
                    "repair_status": status,
                    "repair_reason": reason,
                    "source_block_ordinal": ordinal,
                },
            )
        )


def _root_block(design, p, ordinal: int) -> str:
    with design.case.database.snapshot_session() as session:
        root = session.get(GenerationRun, p.run_id)
        block = session.scalar(
            select(GenerationSegment.id).where(
                GenerationSegment.plan_revision_id == root.plan_revision_id,
                GenerationSegment.ordinal == ordinal,
            )
        )
    assert block is not None
    return block


@pytest.mark.parametrize("status", ["pending", "stopped", "failed"])
def test_an_attempt_cut_off_before_its_decision_is_tried_again(design, status):
    # The pass accepted block 0, staged block 1 and stopped before deciding
    # it: the continuation resumes after block 0, so block 1 is checked.
    p = _ready(design)
    _interrupt_repair_pass(design, p)
    _stage_attempt(design, p, ordinal=1, status=status)
    with design.case.database.snapshot_session() as session:
        found = interrupted_repair_pass(session, p.run_id)
    assert found is not None
    assert found.resume_after_source_id == _root_block(design, p, 0)


def test_an_attempt_interrupted_by_a_take_change_is_tried_again(design):
    # A take choice changed under block 1: recorded not_applied, but no
    # decision on its merits, so the continuation does not skip it.
    p = _ready(design)
    _interrupt_repair_pass(design, p)
    _stage_attempt(design, p, ordinal=1, status="not_applied", reason="selection_changed")
    with design.case.database.snapshot_session() as session:
        found = interrupted_repair_pass(session, p.run_id)
    assert found is not None
    assert found.resume_after_source_id == _root_block(design, p, 0)


def _give_root_a_workflow_job(
    design, p, *, kind: str = "workflow.continue", status: str = "succeeded"
) -> str:
    with design.case.database.immediate_session() as session:
        project_row = session.get(Project, p.source["project_id"])
        workflow = Job(
            workspace_id=project_row.workspace_id,
            project_id=p.source["project_id"],
            session_id=p.source["id"],
            kind=kind,
            status=status,
            payload_json={"session_id": p.source["id"]},
            attempts=1,
        )
        session.add(workflow)
        session.flush()
        session.get(GenerationRun, p.run_id).job_id = workflow.id
        return workflow.id


@pytest.mark.parametrize("interrupted", [False, True])
def test_a_voiceover_a_workflow_generated_accepts_a_repair_job(design, interrupted):
    # A finished workflow no longer runs its own pass, so an explicit repair
    # may queue behind it, for a first request and for a continuation.
    p = _ready(design)
    if interrupted:
        _interrupt_repair_pass(design, p)
    workflow_job_id = _give_root_a_workflow_job(design, p, status="succeeded")
    run_url = f"/api/v1/generation-runs/{p.run_id}"
    if interrupted:
        # The history offers the continuation while nothing runs it.
        listed = body(design.users.owner.get(run_url, headers=design.users.oh), 200)
        assert listed["timing_repair"]["continuable"] is True

    created = body(
        design.users.owner.post(
            f"{run_url}/repair-timing", json={}, headers=design.users.oh
        ),
        202,
    )
    assert created["generation_run_id"] == p.run_id
    assert created["status"] == "queued"
    assert created["reused_job"] is False
    expected: dict[str, object] = {
        "session_id": p.source["id"],
        "generation_run_id": p.run_id,
    }
    if not interrupted:
        expected["repair_thresholds"] = {
            "min_shortfall_ms": 1000,
            "min_shortfall_percent": 20,
            "min_advance_ms": 1000,
            "min_child_span_ms": 1000,
        }
    with design.case.database.snapshot_session() as session:
        job = session.get(Job, created["job_id"])
        assert job is not None and job.kind == "generation.repair-existing"
        # An interrupted pass that froze no thresholds passes none on.
        assert job.payload_json == expected
        assert session.get(GenerationRun, p.run_id).job_id == workflow_job_id
        assert session.get(Job, workflow_job_id).status == "succeeded"

    if interrupted:
        listed = body(design.users.owner.get(run_url, headers=design.users.oh), 200)
        assert listed["timing_repair"]["continuable"] is False


@pytest.mark.parametrize("status", ["queued", "running"])
def test_a_voiceover_a_workflow_is_still_generating_refuses_a_repair_job(design, status):
    # While the workflow job is active the workflow may still run its own
    # automatic repair, so an explicit pass waits for it to finish.
    p = _ready(design)
    _interrupt_repair_pass(design, p)
    _give_root_a_workflow_job(design, p, status=status)
    run_url = f"/api/v1/generation-runs/{p.run_id}"
    error = body(
        design.users.owner.post(
            f"{run_url}/repair-timing", json={}, headers=design.users.oh
        ),
        409,
    )["error"]
    assert error["code"] == "invalid_state"
    assert error["message"] == (
        "This voiceover's workflow is still running. Request a timing repair "
        "once the workflow has finished."
    )
    with design.case.database.snapshot_session() as session:
        assert not list(session.scalars(
            select(Job).where(
                Job.session_id == p.source["id"],
                Job.kind == "generation.repair-existing",
                Job.status == "queued",
            )
        ))
    # The preview only measures, so it still runs for such a voiceover.
    body(
        design.users.owner.post(
            f"{run_url}/repair-timing", json={"preview": True}, headers=design.users.oh
        ),
        202,
    )
    listed = body(design.users.owner.get(run_url, headers=design.users.oh), 200)
    assert listed["timing_repair"]["continuable"] is False


def test_a_voiceover_refreshed_by_outputs_refuses_a_repair_job(design):
    # Only a generation's job or a workflow's may root a repair; any other
    # kind would fail at dispatch.
    p = _ready(design)
    _give_root_a_workflow_job(design, p, kind="outputs.refresh", status="succeeded")
    error = body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{p.run_id}/repair-timing",
            json={},
            headers=design.users.oh,
        ),
        409,
    )["error"]
    assert error["code"] == "invalid_state"
    assert error["message"] == (
        "Timing repair can only be requested for a voiceover generated directly "
        "or by a workflow."
    )
    with design.case.database.snapshot_session() as session:
        assert not list(session.scalars(
            select(Job).where(
                Job.session_id == p.source["id"],
                Job.kind == "generation.repair-existing",
            )
        ))


def test_a_pass_with_more_than_64_accepted_repairs_stays_continuable(design):
    # A long voiceover can accept a repair on hundreds of blocks; the chain
    # from the active child back to the root is followed to its end.
    p = _ready(design)
    state = _interrupt_repair_pass(design, p)
    with design.case.database.immediate_session() as session:
        root = session.get(GenerationRun, p.run_id)
        child = session.get(GenerationRun, state["child_id"])
        number = int(
            session.scalar(
                select(func.max(GenerationRun.sequence_number)).where(
                    GenerationRun.session_id == root.session_id
                )
            )
            or 0
        )
        previous = root.id
        for offset in range(70):
            hop = GenerationRun(
                session_id=root.session_id,
                plan_revision_id=root.plan_revision_id,
                source_generation_run_id=previous,
                job_id=state["job_id"],
                sequence_number=number + offset + 1,
                operation="generate",
                status="completed",
                settings_snapshot_json={"early_repair_parent_run_id": root.id},
            )
            session.add(hop)
            session.flush()
            previous = hop.id
        child.source_generation_run_id = previous
    with design.case.database.snapshot_session() as session:
        found = interrupted_repair_pass(session, p.run_id)
    assert found is not None
    assert found.active_run_id == state["child_id"]


def test_an_earlier_automatic_receipt_does_not_end_a_later_explicit_pass(design):
    # The automatic pass completed without accepting anything; an explicit
    # pass with lower thresholds then accepted a repair and stopped.
    p = _ready(design)
    with design.case.database.immediate_session() as session:
        project_row = session.get(Project, p.source["project_id"])
        session.add(
            Job(
                workspace_id=project_row.workspace_id,
                project_id=p.source["project_id"],
                session_id=p.source["id"],
                kind="generation.run",
                status="succeeded",
                payload_json={"session_id": p.source["id"], "generation_run_id": p.run_id},
                result_json={"repair_completed": True, "repaired_blocks": 0},
                attempts=1,
                created_at=utcnow() - timedelta(hours=1),
            )
        )
    _interrupt_repair_pass(design, p)
    with design.case.database.snapshot_session() as session:
        assert interrupted_repair_pass(session, p.run_id) is not None


def test_an_earlier_pass_that_accepted_nothing_lends_no_position(design):
    # An earlier pass rejected block 1 on its merits and accepted nothing, so
    # a new pass started again; it accepted block 0 and stopped.
    p = _ready(design)
    _stage_attempt(design, p, ordinal=1, status="not_applied")
    _interrupt_repair_pass(design, p)
    with design.case.database.snapshot_session() as session:
        found = interrupted_repair_pass(session, p.run_id)
    assert found is not None
    assert found.resume_after_source_id == _root_block(design, p, 0)


def test_a_workflow_receipt_that_completed_the_pass_ends_it(design):
    # A workflow-driven root keeps its pass receipt in its stage list.
    p = _ready(design)
    _interrupt_repair_pass(design, p)
    with design.case.database.immediate_session() as session:
        project_row = session.get(Project, p.source["project_id"])
        workflow = Job(
            workspace_id=project_row.workspace_id,
            project_id=p.source["project_id"],
            session_id=p.source["id"],
            kind="workflow.continue",
            status="succeeded",
            payload_json={"session_id": p.source["id"]},
            result_json={
                "artifacts": [
                    {"stage": "generation", "repair_completed": True, "repaired_blocks": 1}
                ]
            },
            attempts=1,
        )
        session.add(workflow)
        session.flush()
        session.get(GenerationRun, p.run_id).job_id = workflow.id
    with design.case.database.snapshot_session() as session:
        assert interrupted_repair_pass(session, p.run_id) is None


@pytest.mark.parametrize("status", ["canceled", "failed"])
def test_a_root_that_is_not_completed_refuses_and_is_not_offered(design, status):
    p = _ready(design)
    _interrupt_repair_pass(design, p)
    with design.case.database.immediate_session() as session:
        session.get(GenerationRun, p.run_id).status = status
    error = body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{p.run_id}/repair-timing",
            json={},
            headers=design.users.oh,
        ),
        409,
    )["error"]
    assert error["message"] == (
        "Timing repair requires a completed voiceover on its active speech plan."
    )


def test_a_paused_root_is_not_offered_the_continuation(design):
    p = _ready(design)
    _interrupt_repair_pass(design, p)
    run_url = f"/api/v1/generation-runs/{p.run_id}"
    listed = body(design.users.owner.get(run_url, headers=design.users.oh), 200)
    assert listed["timing_repair"]["continuable"] is True
    with design.case.database.immediate_session() as session:
        root = session.get(GenerationRun, p.run_id)
        root.status = "paused"
        root.pause_requested = True
    listed = body(design.users.owner.get(run_url, headers=design.users.oh), 200)
    assert listed["timing_repair"]["continuable"] is False


def test_timing_repair_continues_an_interrupted_pass(design):
    p = _ready(design)
    thresholds = {
        "min_shortfall_ms": 1200,
        "min_shortfall_percent": 25,
        "min_advance_ms": 900,
        "min_child_span_ms": 800,
    }
    state = _interrupt_repair_pass(design, p, thresholds=thresholds)
    url = f"/api/v1/generation-runs/{p.run_id}/repair-timing"
    run_url = f"/api/v1/generation-runs/{p.run_id}"
    # The history offers the continuation while nothing runs it.
    listed = body(design.users.owner.get(run_url, headers=design.users.oh), 200)
    assert listed["timing_repair"]["continuable"] is True

    created = body(design.users.owner.post(url, json={}, headers=design.users.oh), 202)
    listed = body(design.users.owner.get(run_url, headers=design.users.oh), 200)
    assert listed["timing_repair"]["continuable"] is False
    assert created["generation_run_id"] == p.run_id
    assert created["reused_job"] is False
    with design.case.database.snapshot_session() as session:
        job = session.get(Job, created["job_id"])
        assert job is not None and job.kind == "generation.repair-existing"
        # The continuation names the pass's root and keeps its thresholds.
        assert job.payload_json == {
            "session_id": p.source["id"],
            "generation_run_id": p.run_id,
            "repair_thresholds": thresholds,
        }

    # The active child names the same pass, so it answers with the same job.
    child_url = f"/api/v1/generation-runs/{state['child_id']}/repair-timing"
    repeated = body(
        design.users.owner.post(child_url, json={}, headers=design.users.oh), 200
    )
    assert repeated["job_id"] == created["job_id"]
    assert repeated["reused_job"] is True


def test_timing_repair_refuses_a_paused_interrupted_pass(design):
    p = _ready(design)
    _interrupt_repair_pass(design, p)
    with design.case.database.immediate_session() as session:
        root = session.get(GenerationRun, p.run_id)
        root.status = "paused"
        root.pause_requested = True
    response = design.users.owner.post(
        f"/api/v1/generation-runs/{p.run_id}/repair-timing",
        json={},
        headers=design.users.oh,
    )
    error = body(response, 409)["error"]
    assert error["code"] == "invalid_state"
    assert (
        error["message"]
        == "This voiceover is paused. Resume it to continue its timing repair."
    )


@pytest.mark.parametrize("status", ["queued", "running"])
def test_timing_repair_refuses_a_pass_that_is_still_running(design, status):
    # The automatic pass runs inside the generation job: the plan already
    # holds an accepted child while the root is still running.
    p = _ready(design)
    _interrupt_repair_pass(design, p)
    with design.case.database.immediate_session() as session:
        session.get(GenerationRun, p.run_id).status = status
    response = design.users.owner.post(
        f"/api/v1/generation-runs/{p.run_id}/repair-timing",
        json={},
        headers=design.users.oh,
    )
    error = body(response, 409)["error"]
    assert error["code"] == "invalid_state"
    assert error["message"] == (
        "This voiceover is still running. Its timing repair continues on its own."
    )
    with design.case.database.snapshot_session() as session:
        assert not list(session.scalars(
            select(Job).where(
                Job.session_id == p.source["id"],
                Job.kind == "generation.repair-existing",
                Job.status == "queued",
            )
        ))


def _start_continuation(design, p) -> tuple[dict, dict]:
    state = _interrupt_repair_pass(design, p)
    created = body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{p.run_id}/repair-timing",
            json={},
            headers=design.users.oh,
        ),
        202,
    )
    return state, created


def test_pausing_the_accepted_child_stops_a_continuation(design):
    # The plan shows the child the first part accepted, so that is the run a
    # person pauses; it was staged by the earlier job.
    p = _ready(design)
    state, created = _start_continuation(design, p)
    paused = body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{state['child_id']}/pause",
            headers=design.users.oh,
        ),
        202,
    )
    assert paused["job_id"] == created["job_id"]
    assert paused["status"] == "paused"
    with design.case.database.snapshot_session() as session:
        assert session.get(Job, created["job_id"]).status == "canceled"
        assert session.get(GenerationRun, p.run_id).status == "paused"
        assert session.get(GenerationRun, state["child_id"]).status == "completed"


def test_canceling_the_accepted_child_stops_a_continuation_and_keeps_the_child(design):
    p = _ready(design)
    state, created = _start_continuation(design, p)
    canceled = body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{state['child_id']}/cancel",
            headers=design.users.oh,
        ),
        202,
    )
    assert canceled["job_id"] == created["job_id"]
    with design.case.database.snapshot_session() as session:
        assert session.get(Job, created["job_id"]).status == "canceled"
        assert session.get(GenerationRun, p.run_id).status == "completed"
        child = session.get(GenerationRun, state["child_id"])
        # The accepted child holds the active revision's audio.
        assert child.status == "completed"
        assert child.cancel_requested is False


def test_canceling_a_child_this_part_accepted_keeps_its_audio_and_status(design):
    # The running part accepted a block and is still working when its
    # accepted child is canceled: the job stops, the child keeps its audio and
    # status.
    p = _ready(design)
    _install_completed_root_job(design, p)
    created = body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{p.run_id}/repair-timing",
            json={},
            headers=design.users.oh,
        ),
        202,
    )
    child_id = _add_repair_child(design, p, created["job_id"], status="completed")
    body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{child_id}/cancel", headers=design.users.oh
        ),
        202,
    )
    with design.case.database.snapshot_session() as session:
        assert session.get(Job, created["job_id"]).status == "canceled"
        child = session.get(GenerationRun, child_id)
        assert child.status == "completed"
        assert child.cancel_requested is False


def _resume_root_under_a_running_job(design, p) -> str:
    """The voiceover resumed: its generation job continues the pass."""

    with design.case.database.immediate_session() as session:
        project_row = session.get(Project, p.source["project_id"])
        job = Job(
            workspace_id=project_row.workspace_id,
            project_id=p.source["project_id"],
            session_id=p.source["id"],
            kind="generation.run",
            status="running",
            payload_json={"session_id": p.source["id"], "generation_run_id": p.run_id},
            attempts=1,
        )
        session.add(job)
        session.flush()
        root = session.get(GenerationRun, p.run_id)
        root.job_id = job.id
        root.status = "running"
        return job.id


def test_pausing_an_accepted_child_pauses_the_resumed_voiceover_continuing_it(design):
    p = _ready(design)
    state = _interrupt_repair_pass(design, p)
    _resume_root_under_a_running_job(design, p)
    paused = body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{state['child_id']}/pause",
            headers=design.users.oh,
        ),
        202,
    )
    assert paused["id"] == p.run_id
    with design.case.database.snapshot_session() as session:
        root = session.get(GenerationRun, p.run_id)
        assert root.status == "pausing"
        assert root.pause_requested is True
        assert session.get(GenerationRun, state["child_id"]).status == "completed"


def test_a_stop_on_a_rejected_child_does_not_reach_the_resumed_voiceover(design):
    # A child a later check rejected keeps its marker and completed status,
    # but the plan no longer holds it: it is history, not the voiceover.
    p = _ready(design)
    state = _interrupt_repair_pass(design, p)
    rejected = _add_repair_child(design, p, state["job_id"], status="completed")
    _resume_root_under_a_running_job(design, p)
    design.users.owner.post(
        f"/api/v1/generation-runs/{rejected}/pause", headers=design.users.oh
    )
    design.users.owner.post(
        f"/api/v1/generation-runs/{rejected}/cancel", headers=design.users.oh
    )
    with design.case.database.snapshot_session() as session:
        root = session.get(GenerationRun, p.run_id)
        assert root.status == "running"
        assert root.pause_requested is False
        assert root.cancel_requested is False


def test_a_stop_on_a_rejected_child_does_not_stop_a_running_continuation(design):
    # The explicit continuation is queued; a child an earlier job staged and a
    # later check rejected is not part of it.
    p = _ready(design)
    state, created = _start_continuation(design, p)
    rejected = _add_repair_child(design, p, state["job_id"], status="completed")
    design.users.owner.post(
        f"/api/v1/generation-runs/{rejected}/cancel", headers=design.users.oh
    )
    design.users.owner.post(
        f"/api/v1/generation-runs/{rejected}/pause", headers=design.users.oh
    )
    with design.case.database.snapshot_session() as session:
        assert session.get(Job, created["job_id"]).status == "queued"
        root = session.get(GenerationRun, p.run_id)
        assert root.status == "completed"
        assert root.pause_requested is False


def test_canceling_an_accepted_child_stops_the_resumed_voiceover_continuing_it(design):
    p = _ready(design)
    state = _interrupt_repair_pass(design, p)
    job_id = _resume_root_under_a_running_job(design, p)
    canceled = body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{state['child_id']}/cancel",
            headers=design.users.oh,
        ),
        202,
    )
    assert canceled["id"] == p.run_id
    assert canceled["job_id"] == job_id
    with design.case.database.snapshot_session() as session:
        assert session.get(GenerationRun, p.run_id).cancel_requested is True
        assert session.get(Job, job_id).status in {"cancel_requested", "canceled"}
        child = session.get(GenerationRun, state["child_id"])
        assert child.status == "completed"
        assert child.cancel_requested is False


def test_timing_repair_admission_is_idempotent_and_queues_only_one_job(design):
    p = _ready(design)
    url = f"/api/v1/generation-runs/{p.run_id}/repair-timing"
    headers = {**design.users.oh, "Idempotency-Key": "timing-finished-lecture-v1"}
    first = design.users.owner.post(url, json={}, headers=headers)
    created = body(first, 202)
    assert created["generation_run_id"] == p.run_id
    assert created["reused_job"] is False
    repeated = design.users.owner.post(url, json={}, headers=headers)
    assert body(repeated, 202) == created
    assert repeated.headers.get("Idempotency-Replayed") == "true"
    later = body(design.users.owner.post(url, json={}, headers=design.users.oh), 200)
    assert later["job_id"] == created["job_id"]
    assert later["reused_job"] is True
    with design.case.database.snapshot_session() as session:
        jobs = list(session.scalars(
            select(Job).where(
                Job.session_id == p.source["id"],
                Job.kind == "generation.repair-existing",
            )
        ))
        assert len(jobs) == 1
        assert jobs[0].id == created["job_id"]
        assert jobs[0].payload_json == {
            "session_id": p.source["id"],
            "generation_run_id": p.run_id,
            "repair_thresholds": {
                "min_shortfall_ms": 1000,
                "min_shortfall_percent": 20,
                "min_advance_ms": 1000,
                "min_child_span_ms": 1000,
            },
        }


def test_timing_repair_rejects_active_runs_and_extra_body_parameters(design):
    p = _ready(design)
    url = f"/api/v1/generation-runs/{p.run_id}/repair-timing"
    assert design.users.owner.post(
        url, json={"force": True}, headers=design.users.oh
    ).status_code == 422
    with design.case.database.immediate_session() as session:
        run = session.get(GenerationRun, p.run_id)
        run.status = "paused"
    response = design.users.owner.post(url, json={}, headers=design.users.oh)
    assert response.status_code == 409


_DIRECTED_REFUSAL = (
    "Timing repair is not available for a voiceover generated with casting or "
    "performance directions. A repair replaces speech blocks, and the speaker "
    "plan is reviewed block by block. Split the affected blocks in the speech "
    "plan, review the speaker plan, and regenerate them instead."
)


def _set_direction(design, p, key: str) -> None:
    with design.case.database.immediate_session() as session:
        run = session.get(GenerationRun, p.run_id)
        run.settings_snapshot_json = {
            **run.settings_snapshot_json,
            "tts": {**run.settings_snapshot_json["tts"], key: True},
        }


def _count_jobs(design, p, kind: str) -> int:
    with design.case.database.snapshot_session() as session:
        return int(
            session.scalar(
                select(func.count())
                .select_from(Job)
                .where(Job.session_id == p.source["id"], Job.kind == kind)
            )
            or 0
        )


def test_timing_repair_refuses_a_casting_voiceover(design):
    """A repair replaces blocks whose speaker plan was reviewed by hand."""

    p = _ready(design)
    _set_direction(design, p, "casting_enabled")
    url = f"/api/v1/generation-runs/{p.run_id}/repair-timing"
    response = design.users.owner.post(url, json={}, headers=design.users.oh)
    error = body(response, 409)["error"]
    assert error["code"] == "invalid_state"
    assert error["message"] == _DIRECTED_REFUSAL
    assert _count_jobs(design, p, "generation.repair-existing") == 0
    # The same fixture without the direction is still accepted, so the refusal
    # is the casting flag and not the fixture.
    with design.case.database.immediate_session() as session:
        run = session.get(GenerationRun, p.run_id)
        tts = dict(run.settings_snapshot_json["tts"])
        tts.pop("casting_enabled")
        run.settings_snapshot_json = {**run.settings_snapshot_json, "tts": tts}
    accepted = body(
        design.users.owner.post(url, json={}, headers=design.users.oh), 202
    )
    assert accepted["generation_run_id"] == p.run_id


def test_timing_repair_preview_refuses_a_performance_voiceover(design):
    """The preview must not offer a repair the repair itself would refuse."""

    p = _ready(design)
    _set_direction(design, p, "performance_enabled")
    url = f"/api/v1/generation-runs/{p.run_id}/repair-timing"
    response = design.users.owner.post(
        url, json={"preview": True}, headers=design.users.oh
    )
    error = body(response, 409)["error"]
    assert error["code"] == "invalid_state"
    assert error["message"] == _DIRECTED_REFUSAL
    assert _count_jobs(design, p, "generation.repair-preview") == 0


def test_timing_repair_failure_is_visible_and_keeps_root_generation_job(design):
    p = _ready(design)
    root_job_id = _install_completed_root_job(design, p)
    url = f"/api/v1/generation-runs/{p.run_id}/repair-timing"
    created = body(design.users.owner.post(url, json={}, headers=design.users.oh), 202)
    claimed = _claim(design, created["job_id"])
    assert design.services.jobs.fail(
        claimed.id,
        "repair-http-worker",
        "synthetic_repair_failure",
        "Synthetic repair failure.",
        lease_generation=claimed.lease_generation,
    )

    detail = body(
        design.users.owner.get(f"/api/v1/generation-runs/{p.run_id}"), 200
    )
    repair = detail["timing_repair"]
    assert repair["status"] == "failed"
    assert repair["error_code"] == "synthetic_repair_failure"
    assert repair["error_message"] == "Synthetic repair failure."
    assert detail["job_id"] == root_job_id
    with design.case.database.snapshot_session() as session:
        assert session.get(GenerationRun, p.run_id).job_id == root_job_id


def test_timing_repair_skip_is_visible_and_retryable(design):
    p = _ready(design)
    url = f"/api/v1/generation-runs/{p.run_id}/repair-timing"
    created = body(design.users.owner.post(url, json={}, headers=design.users.oh), 202)
    claimed = _claim(design, created["job_id"])
    design.services.jobs.complete(
        claimed.id,
        "repair-http-worker",
        {
            "repair_checked_blocks": 0,
            "repaired_blocks": 0,
            "repair_rejection_reasons": {"missing_source_semantic_context": 1},
        },
        lease_generation=claimed.lease_generation,
    )

    detail = body(
        design.users.owner.get(f"/api/v1/generation-runs/{p.run_id}"), 200
    )
    repair = detail["timing_repair"]
    assert repair["status"] == "skipped"
    assert repair["reason"] == "missing_source_semantic_context"
    assert repair["repair_rejection_reasons"] == {
        "missing_source_semantic_context": 1
    }

    retried = body(
        design.users.owner.post(url, json={}, headers=design.users.oh), 202
    )
    assert retried["reused_job"] is False
    assert retried["job_id"] != created["job_id"]

    again = _claim(design, retried["job_id"])
    design.services.jobs.complete(
        again.id,
        "repair-http-worker",
        {
            "repair_checked_blocks": 3,
            "repaired_blocks": 0,
            "repair_rejection_reasons": {},
        },
        lease_generation=again.lease_generation,
    )
    reused = body(
        design.users.owner.post(url, json={}, headers=design.users.oh), 200
    )
    assert reused["reused_job"] is True
    assert reused["job_id"] == retried["job_id"]


def test_timing_repair_legacy_stopped_receipt_is_retryable(design):
    """Older stopped receipts lack repair_completed but are still retryable."""

    p = _ready(design)
    _install_completed_root_job(design, p)
    url = f"/api/v1/generation-runs/{p.run_id}/repair-timing"
    created = body(design.users.owner.post(url, json={}, headers=design.users.oh), 202)
    claimed = _claim(design, created["job_id"])
    design.services.jobs.complete(
        claimed.id,
        "repair-http-worker",
        {
            "repair_checked_blocks": 2,
            "repaired_blocks": 0,
            "repair_rejection_reasons": {"generation_stopped": 1},
        },
        lease_generation=claimed.lease_generation,
    )

    detail = body(
        design.users.owner.get(f"/api/v1/generation-runs/{p.run_id}"), 200
    )
    repair = detail["timing_repair"]
    assert repair["status"] == "partial"
    # The legacy receipt never recorded repair_completed; it stays unknown
    # rather than being invented as a completed pass.
    assert repair["pass_completed"] is None

    retried = body(
        design.users.owner.post(url, json={}, headers=design.users.oh), 202
    )
    assert retried["reused_job"] is False
    assert retried["job_id"] != created["job_id"]


def test_timing_repair_cancel_closes_staged_child(design):
    p = _ready(design)
    url = f"/api/v1/generation-runs/{p.run_id}/repair-timing"
    created = body(design.users.owner.post(url, json={}, headers=design.users.oh), 202)
    child_id = _add_repair_child(design, p, created["job_id"], status="queued")

    design.services.jobs.request_cancel(created["job_id"])

    with design.case.database.snapshot_session() as session:
        assert session.get(Job, created["job_id"]).status == "canceled"
        assert session.get(GenerationRun, child_id).status == "canceled"


def test_timing_repair_stale_job_fails_staged_child(design):
    p = _ready(design)
    url = f"/api/v1/generation-runs/{p.run_id}/repair-timing"
    created = body(design.users.owner.post(url, json={}, headers=design.users.oh), 202)
    child_id = _add_repair_child(design, p, created["job_id"], status="running")
    with design.case.database.immediate_session() as session:
        job = session.get(Job, created["job_id"])
        job.status = "running"
        job.lease_owner = "dead-repair-worker"
        job.lease_expires_at = utcnow() - timedelta(minutes=1)
        job.attempts = job.max_attempts

    design.services.jobs.reconcile()

    with design.case.database.snapshot_session() as session:
        assert session.get(Job, created["job_id"]).status == "failed"
        assert session.get(GenerationRun, child_id).status == "failed"


def test_timing_repair_pause_stops_active_child_and_resumes_root(design):
    p = _ready(design)
    root_job_id = _install_completed_root_job(design, p)
    created = body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{p.run_id}/repair-timing",
            json={},
            headers=design.users.oh,
        ),
        202,
    )
    child_id = _add_repair_child(design, p, created["job_id"], status="queued")

    paused = body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{child_id}/pause", headers=design.users.oh
        ),
        202,
    )
    assert paused["status"] == "paused"
    assert paused["job_id"] == created["job_id"]
    with design.case.database.snapshot_session() as session:
        root = session.get(GenerationRun, p.run_id)
        assert root.status == "paused"
        assert root.pause_requested is True
        assert root.job_id == root_job_id
        assert session.get(Job, created["job_id"]).status == "canceled"
        assert session.get(GenerationRun, child_id).status == "canceled"

    resumed = body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{p.run_id}/resume", headers=design.users.oh
        ),
        202,
    )
    assert resumed["status"] == "queued"
    with design.case.database.snapshot_session() as session:
        assert session.get(GenerationRun, p.run_id).status == "queued"
        assert session.get(Job, resumed["job_id"]).kind == "generation.run"


def test_timing_repair_cancel_stops_active_child_without_canceling_root(design):
    p = _ready(design)
    root_job_id = _install_completed_root_job(design, p)
    created = body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{p.run_id}/repair-timing",
            json={},
            headers=design.users.oh,
        ),
        202,
    )
    child_id = _add_repair_child(design, p, created["job_id"], status="queued")

    canceled = body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{child_id}/cancel", headers=design.users.oh
        ),
        202,
    )
    assert canceled["status"] == "canceled"
    assert canceled["job_id"] == created["job_id"]
    with design.case.database.snapshot_session() as session:
        root = session.get(GenerationRun, p.run_id)
        assert root.status == "completed"
        assert root.cancel_requested is False
        assert root.job_id == root_job_id
        assert session.get(Job, created["job_id"]).status == "canceled"
        assert session.get(GenerationRun, child_id).status == "canceled"


def test_timing_repair_cancel_leaves_completed_run_unmodified(design):
    p = _ready(design)
    root_job_id = _install_completed_root_job(design, p)
    with design.case.database.snapshot_session() as session:
        before = session.get(GenerationRun, p.run_id)
        before_updated_at = before.updated_at
    canceled = body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{p.run_id}/cancel", headers=design.users.oh
        ),
        202,
    )
    assert canceled["status"] == "completed"
    assert canceled["job_id"] == root_job_id
    with design.case.database.snapshot_session() as session:
        root = session.get(GenerationRun, p.run_id)
        assert root.status == "completed"
        assert root.updated_at == before_updated_at
        assert root.cancel_requested is False
        assert root.pause_requested is False
        assert session.get(Job, root_job_id).status == "succeeded"


def test_timing_repair_controls_ignore_another_root_or_session_job(design):
    p = _ready(design)
    created = body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{p.run_id}/repair-timing",
            json={},
            headers=design.users.oh,
        ),
        202,
    )
    with design.case.database.immediate_session() as session:
        root = session.get(GenerationRun, p.run_id)
        other = GenerationRun(
            session_id=root.session_id,
            plan_revision_id=root.plan_revision_id,
            job_id=created["job_id"],
            sequence_number=2,
            operation="generate",
            status="queued",
            settings_snapshot_json={"tts": {"model": "test"}},
        )
        session.add(other)
        session.flush()
        other_id = other.id

    canceled = body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{other_id}/cancel", headers=design.users.oh
        ),
        202,
    )
    assert canceled["status"] == "canceled"
    with design.case.database.snapshot_session() as session:
        assert session.get(Job, created["job_id"]).status == "queued"
        assert session.get(GenerationRun, p.run_id).status == "completed"
        assert session.get(GenerationRun, other_id).status == "canceled"

    with design.case.database.snapshot_session() as session:
        project_row = session.get(Project, p.source["project_id"])
        workspace_id = project_row.workspace_id
    foreign_source = design.services.sessions.create(
        "Foreign timing root",
        workflow_kind="voiceover",
        project_id=p.source["project_id"],
        workspace_id=workspace_id,
    )
    foreign_plan = design.services.generation.create_plan(
        foreign_source.id,
        source_revision_id=None,
        settings={},
        segments=[{"text": "Foreign root text."}],
    )
    with design.case.database.immediate_session() as session:
        foreign_root = GenerationRun(
            session_id=foreign_source.id,
            plan_revision_id=foreign_plan["active_revision_id"],
            status="completed",
            settings_snapshot_json={"tts": {"speech_block_early_repair_enabled": True}},
        )
        session.add(foreign_root)
        session.flush()
        foreign_job = design.services.jobs.enqueue_in_session(
            session,
            "generation.repair-existing",
            {
                "session_id": foreign_source.id,
                "generation_run_id": foreign_root.id,
            },
            session_id=foreign_source.id,
        )
        other = session.get(GenerationRun, other_id)
        other.status = "queued"
        other.job_id = foreign_job.id
        foreign_root_id, foreign_job_id = foreign_root.id, foreign_job.id
    canceled = body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{other_id}/cancel", headers=design.users.oh
        ),
        202,
    )
    assert canceled["status"] == "canceled"
    with design.case.database.snapshot_session() as session:
        assert session.get(Job, foreign_job_id).status == "queued"
        assert session.get(GenerationRun, foreign_root_id).status == "completed"


def test_timing_repair_history_probe_reads_audio_enabled_override(design):
    p = _ready(design)
    with design.case.database.immediate_session() as session:
        root = session.get(GenerationRun, p.run_id)
        tts = dict(root.settings_snapshot_json["tts"])
        tts.pop("speech_block_early_repair_enabled", None)
        root.settings_snapshot_json = {
            **root.settings_snapshot_json,
            "tts": tts,
            "audio": {
                **dict(root.settings_snapshot_json.get("audio") or {}),
                "speech_block_early_repair_enabled": True,
            },
        }
    with design.case.database.immediate_session() as session:
        job = design.services.jobs.enqueue_in_session(
            session,
            "generation.repair-existing",
            {"session_id": p.source["id"], "generation_run_id": p.run_id},
            session_id=p.source["id"],
        )
        job_id = job.id
    detail = body(
        design.users.owner.get(f"/api/v1/generation-runs/{p.run_id}"), 200
    )
    assert detail["status"] == "running"
    assert detail["phase"] == "repairing_timing"
    assert detail["timing_repair"]["status"] == "running"
    with design.case.database.snapshot_session() as session:
        assert session.get(Job, job_id).status == "queued"


def test_repair_job_api_exposes_its_generation_run_id(design):
    p = _ready(design)
    url = f"/api/v1/generation-runs/{p.run_id}/repair-timing"
    created = body(design.users.owner.post(url, json={}, headers=design.users.oh), 202)
    job = body(design.users.owner.get(f"/api/v1/jobs/{created['job_id']}"), 200)
    assert job["kind"] == "generation.repair-existing"
    assert job["generation_run_id"] == p.run_id


def test_workflow_snapshot_marks_active_repair_as_the_generation_job(design):
    p = _ready(design)
    url = f"/api/v1/generation-runs/{p.run_id}/repair-timing"
    created = body(design.users.owner.post(url, json={}, headers=design.users.oh), 202)
    _claim(design, created["job_id"])

    snapshot = body(
        design.users.owner.get(f"/api/v1/sessions/{p.source['id']}/workflow"), 200
    )
    stage = next(
        item for item in snapshot["stages"] if item["key"] == "generate_audio"
    )
    assert stage["job_id"] == created["job_id"]
    assert stage["status"] == "running"


def test_timing_repair_history_ignores_canceled_attempt_after_resume(design):
    """A resumed generation owns history; its canceled repair is not the result."""

    p = _ready(design)
    root_job_id = _install_completed_root_job(design, p)
    url = f"/api/v1/generation-runs/{p.run_id}/repair-timing"
    created = body(design.users.owner.post(url, json={}, headers=design.users.oh), 202)
    repair_claim = _claim(design, created["job_id"])
    _add_repair_child(design, p, created["job_id"], status="running")

    paused = body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{p.run_id}/pause", headers=design.users.oh
        ),
        202,
    )
    assert paused["status"] == "paused"
    assert design.services.jobs.cancel_owned(
        created["job_id"],
        repair_claim.lease_owner,
        lease_generation=repair_claim.lease_generation,
    )

    resumed = body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{p.run_id}/resume", headers=design.users.oh
        ),
        202,
    )
    resumed_job_id = resumed["job_id"]
    resume_claim = _claim(design, resumed_job_id)
    repaired_id = _add_repair_child(design, p, resumed_job_id, status="completed")
    _mark_repair_revision_applied(design, p)
    design.services.jobs.complete(
        resumed_job_id,
        resume_claim.lease_owner,
        {
            "source_generation_run_id": p.run_id,
            "repair_checked_blocks": 2,
            "repaired_blocks": 1,
            "repair_rejection_reasons": {},
        },
        lease_generation=resume_claim.lease_generation,
    )

    detail = body(
        design.users.owner.get(f"/api/v1/generation-runs/{p.run_id}"), 200
    )
    assert detail["status"] == "completed"
    assert detail["job_id"] == resumed_job_id
    repair = detail["timing_repair"]
    assert repair["status"] == "completed"
    assert repair["result_generation_run_id"] == repaired_id
    assert detail["result_generation_run_id"] == repaired_id
    assert any(
        version["generation_run_id"] == repaired_id
        and version["repair_status"] == "applied"
        for version in repair["versions"]
    )
    with design.case.database.snapshot_session() as session:
        root = session.get(GenerationRun, p.run_id)
        assert root.status == "completed"
        assert root.job_id == resumed_job_id
        assert root.job_id != root_job_id


def test_timing_repair_stale_cancel_requested_job_never_hijacks_resumed_root(design):
    """Immediate pause/resume/cancel must control the new generation attempt."""

    p = _ready(design)
    _install_completed_root_job(design, p)
    created = body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{p.run_id}/repair-timing",
            json={},
            headers=design.users.oh,
        ),
        202,
    )
    _claim(design, created["job_id"])
    _add_repair_child(design, p, created["job_id"], status="running")
    body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{p.run_id}/pause", headers=design.users.oh
        ),
        202,
    )
    with design.case.database.snapshot_session() as session:
        assert session.get(Job, created["job_id"]).status == "cancel_requested"

    resumed = body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{p.run_id}/resume", headers=design.users.oh
        ),
        202,
    )
    canceled = body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{p.run_id}/cancel", headers=design.users.oh
        ),
        202,
    )
    assert canceled["job_id"] == resumed["job_id"]
    with design.case.database.snapshot_session() as session:
        root = session.get(GenerationRun, p.run_id)
        assert root.status == "canceled"
        assert root.cancel_requested is False
        assert session.get(Job, resumed["job_id"]).status == "canceled"
        # The superseded repair still owns its own cancellation handshake.
        assert session.get(Job, created["job_id"]).status == "cancel_requested"


def test_timing_repair_stale_job_cannot_pause_completed_resumed_root(design):
    """A newer generation job fences an unacknowledged stale repair."""

    p = _ready(design)
    _install_completed_root_job(design, p)
    created = body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{p.run_id}/repair-timing",
            json={},
            headers=design.users.oh,
        ),
        202,
    )
    _claim(design, created["job_id"])
    body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{p.run_id}/pause", headers=design.users.oh
        ),
        202,
    )
    resumed = body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{p.run_id}/resume", headers=design.users.oh
        ),
        202,
    )
    # The queue starts it only once the stopped one has ended. Here that one hangs, and
    # its session was freed by hand.
    with design.case.database.immediate_session() as session:
        resume_claim = session.get_one(Job, resumed["job_id"])
        resume_claim.status = "running"
        resume_claim.lease_owner = "repair-http-worker"
        resume_claim.lease_generation += 1
        resume_claim.lease_expires_at = utcnow() + timedelta(minutes=5)
        session.flush()
        session.expunge(resume_claim)
    design.services.jobs.complete(
        resumed["job_id"],
        resume_claim.lease_owner,
        {
            "source_generation_run_id": p.run_id,
            "repair_checked_blocks": 2,
            "repaired_blocks": 0,
            "repair_rejection_reasons": {},
        },
        lease_generation=resume_claim.lease_generation,
    )

    response = design.users.owner.post(
        f"/api/v1/generation-runs/{p.run_id}/pause", headers=design.users.oh
    )
    assert response.status_code == 409
    with design.case.database.snapshot_session() as session:
        root = session.get(GenerationRun, p.run_id)
        assert root.status == "completed"
        assert root.pause_requested is False
        assert session.get(Job, created["job_id"]).status == "cancel_requested"


def test_timing_repair_request_waits_for_cancellation_then_starts_fresh(design):
    """Never reuse a cancel_requested repair; retry once it is terminal."""

    p = _ready(design)
    _install_completed_root_job(design, p)
    url = f"/api/v1/generation-runs/{p.run_id}/repair-timing"
    created = body(design.users.owner.post(url, json={}, headers=design.users.oh), 202)
    repair_claim = _claim(design, created["job_id"])
    canceled = body(
        design.users.owner.post(
            f"/api/v1/generation-runs/{p.run_id}/cancel", headers=design.users.oh
        ),
        202,
    )
    assert canceled["status"] == "completed"
    with design.case.database.snapshot_session() as session:
        assert session.get(Job, created["job_id"]).status == "cancel_requested"

    blocked = design.users.owner.post(url, json={}, headers=design.users.oh)
    assert blocked.status_code == 409
    with design.case.database.snapshot_session() as session:
        jobs = list(
            session.scalars(
                select(Job).where(
                    Job.session_id == p.source["id"],
                    Job.kind == "generation.repair-existing",
                )
            )
        )
        assert [job.id for job in jobs] == [created["job_id"]]

    assert design.services.jobs.cancel_owned(
        created["job_id"],
        repair_claim.lease_owner,
        lease_generation=repair_claim.lease_generation,
    )
    retried = body(
        design.users.owner.post(url, json={}, headers=design.users.oh), 202
    )
    assert retried["reused_job"] is False
    assert retried["job_id"] != created["job_id"]
    with design.case.database.snapshot_session() as session:
        jobs = list(
            session.scalars(
                select(Job).where(
                    Job.session_id == p.source["id"],
                    Job.kind == "generation.repair-existing",
                )
            )
        )
        assert len(jobs) == 2
        assert session.get(Job, created["job_id"]).status == "canceled"


def test_timing_repair_rejects_a_malformed_body_before_any_job(design):
    """Truncated JSON is a bad request, not an empty body admitting a repair."""

    p = _ready(design)
    url = f"/api/v1/generation-runs/{p.run_id}/repair-timing"
    malformed = design.users.owner.post(
        url,
        data='{"preview": tru',
        content_type="application/json",
        headers=design.users.oh,
    )
    assert malformed.status_code == 400
    error = malformed.get_json()["error"]
    assert error["code"] == "invalid_request"
    assert error["message"] == "Request body must be valid JSON."
    with design.case.database.snapshot_session() as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(Job)
                .where(
                    Job.session_id == p.source["id"],
                    Job.kind.in_(
                        ("generation.repair-existing", "generation.repair-preview")
                    ),
                )
            )
            == 0
        )

    # An empty body still means the documented default of no preview.
    empty = body(
        design.users.owner.post(url, data="", headers=design.users.oh), 202
    )
    assert empty["reused_job"] is False
    with design.case.database.snapshot_session() as session:
        job = session.get(Job, empty["job_id"])
        assert job is not None and job.kind == "generation.repair-existing"


def test_timing_repair_preview_replays_the_same_idempotency_key(design):
    """A retried preview must replay its receipt, not queue a second job."""

    p = _ready(design)
    url = f"/api/v1/generation-runs/{p.run_id}/repair-timing"
    headers = {**design.users.oh, "Idempotency-Key": "timing-preview-replay-v1"}
    first = design.users.owner.post(url, json={"preview": True}, headers=headers)
    created = body(first, 202)
    repeated = design.users.owner.post(url, json={"preview": True}, headers=headers)
    assert repeated.status_code == 202
    assert body(repeated, 202) == created
    assert repeated.headers.get("Idempotency-Replayed") == "true"
    with design.case.database.snapshot_session() as session:
        jobs = list(
            session.scalars(
                select(Job).where(
                    Job.session_id == p.source["id"],
                    Job.kind == "generation.repair-preview",
                )
            )
        )
        assert [job.id for job in jobs] == [created["job_id"]]


def test_timing_repair_preview_reuses_a_job_only_for_the_same_thresholds(design):
    """A queued preview measured with other thresholds cannot answer a new one."""

    p = _ready(design)
    url = f"/api/v1/generation-runs/{p.run_id}/repair-timing"
    created = body(
        design.users.owner.post(url, json={"preview": True}, headers=design.users.oh),
        202,
    )
    with design.case.database.snapshot_session() as session:
        assert session.get(Job, created["job_id"]).payload_json["repair_thresholds"] == {
            "min_shortfall_ms": 1000,
            "min_shortfall_percent": 20,
            "min_advance_ms": 1000,
            "min_child_span_ms": 1000,
        }

    changed = design.users.owner.put(
        f"/api/v1/sessions/{p.source['id']}/settings/tts",
        json={"value": {"speech_block_early_repair_min_shortfall_ms": 750}},
        headers={**design.users.oh, "If-Match": '"0"'},
    )
    body(changed, 200)

    fresh = body(
        design.users.owner.post(url, json={"preview": True}, headers=design.users.oh),
        202,
    )
    assert fresh["reused_job"] is False
    assert fresh["job_id"] != created["job_id"]
    with design.case.database.snapshot_session() as session:
        job = session.get(Job, fresh["job_id"])
        assert job is not None
        assert job.payload_json["repair_thresholds"]["min_shortfall_ms"] == 750

    # The same thresholds are reusable again.
    again = body(
        design.users.owner.post(url, json={"preview": True}, headers=design.users.oh),
        200,
    )
    assert again["reused_job"] is True
    assert again["job_id"] == fresh["job_id"]


def test_active_repair_does_not_report_the_root_jobs_inline_pass(design):
    """The root receipt belongs to the first pass, not to a repair in flight."""

    p = _ready(design)
    _install_completed_root_job(design, p)
    url = f"/api/v1/generation-runs/{p.run_id}/repair-timing"
    created = body(design.users.owner.post(url, json={}, headers=design.users.oh), 202)

    detail = body(
        design.users.owner.get(f"/api/v1/generation-runs/{p.run_id}"), 200
    )
    repair = detail["timing_repair"]
    assert detail["status"] == "running"
    assert repair["status"] == "running"
    # The inline pass checked two blocks; the repair has written nothing yet.
    assert repair["checked_count"] is None
    assert repair["candidate_count"] is None
    assert repair["attempted_count"] is None
    assert repair["pass_completed"] is False
    assert detail["job_id"] != created["job_id"]
