"""Plan execution honours its own settings and refuses a busy stage."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from tests import test_web_workflow_plans as workflow_plans

# The base class is always named through its module: a name of its own here would
# make pytest collect its tests a second time.


@pytest.fixture
def case():
    value = workflow_plans.WorkflowExecutionPlanTests()
    value.setUp()
    try:
        yield value
    finally:
        value.tearDown()


def test_plan_override_for_a_finished_prerequisite_translates_again(case):
    sid, _tid = workflow_plans.WorkflowExecutionPlanTests._voiceover_session_with_translation(
        case,
        dispatch_kind="translation",
        fingerprint={
            "executor": "dispatch",
            "dispatch_kind": "translation",
            "target_language": "en",
        },
    )
    plan = workflow_plans.WorkflowExecutionPlanTests._plan(
        case,
        sid,
        target_stage="generate_audio",
        overrides={"translation": {"target_language": "de"}},
    )
    translate = next(step for step in plan["ordered_steps"] if step["stage"] == "translate")
    assert translate["decision"] == "run"


def test_two_plans_for_the_same_stage_cannot_both_execute(case):
    sid, _tid = workflow_plans.WorkflowExecutionPlanTests._voiceover_session_with_translation(
        case,
        dispatch_kind="translation",
        fingerprint={
            "executor": "dispatch",
            "dispatch_kind": "translation",
            "target_language": "en",
        },
    )
    first = workflow_plans.WorkflowExecutionPlanTests._plan(
        case, sid, target_stage="generate_audio"
    )
    second = workflow_plans.WorkflowExecutionPlanTests._plan(
        case, sid, target_stage="generate_audio"
    )
    assert (
        workflow_plans.WorkflowExecutionPlanTests._execute(
            case, first, key="fence-first"
        ).status_code
        == 202
    )
    conflict = workflow_plans.WorkflowExecutionPlanTests._execute(case, second, key="fence-second")
    assert conflict.status_code == 409, conflict.get_json()
    payload = conflict.get_json()
    assert payload["error"]["code"] == "stage_already_running"
    assert payload["error"]["details"]["job_id"]


def test_execution_during_maintenance_names_the_maintenance(case):
    sid, _tid = workflow_plans.WorkflowExecutionPlanTests._voiceover_session_with_translation(
        case,
        dispatch_kind="translation",
        fingerprint={
            "executor": "dispatch",
            "dispatch_kind": "translation",
            "target_language": "en",
        },
    )
    plan = workflow_plans.WorkflowExecutionPlanTests._plan(case, sid, target_stage="generate_audio")
    with patch(
        "pandrator.web.jobs.jobs.ensure_app_job_allowed",
        side_effect=ValueError(
            "Cannot enqueue Pandrator work while audio.cpp model maintenance is active."
        ),
    ):
        response = workflow_plans.WorkflowExecutionPlanTests._execute(
            case, plan, key="fence-maintenance"
        )
    assert response.status_code == 409, response.get_json()
    assert response.get_json()["error"]["code"] == "maintenance_active"


def test_plan_with_target_translate_shows_translate_running(case):
    sid, _tid = workflow_plans.WorkflowExecutionPlanTests._voiceover_session_with_translation(
        case,
        dispatch_kind="translation",
        fingerprint={
            "executor": "dispatch",
            "dispatch_kind": "translation",
            "target_language": "en",
        },
    )
    plan = workflow_plans.WorkflowExecutionPlanTests._plan(
        case,
        sid,
        target_stage="translate",
        overrides={"translation": {"target_language": "de"}},
    )
    assert (
        workflow_plans.WorkflowExecutionPlanTests._execute(
            case, plan, key="fence-translate"
        ).status_code
        == 202
    ), plan
    snapshot = case.extension["services"].workflows.snapshot(sid)
    by_stage = {str(item.get("key") or ""): item for item in snapshot.get("stages") or []}
    assert by_stage["translate"].get("job_id")
    assert not by_stage["generate_audio"].get("job_id")
