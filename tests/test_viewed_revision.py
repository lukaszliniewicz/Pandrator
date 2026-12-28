"""Which plan revision an edit and a run's block load are made through.

A block ID will soon name a block that several revisions list, so an edit says
which revision it is looking at. The two PATCH routes carry that revision to the
block writers, and a load that already knows a run's revision reads the block
there instead of through the listing a bare ID resolves to.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator

import pytest
from sqlalchemy import event, insert

from pandrator.web import models as m
from pandrator.web import plan_blocks
from pandrator.web.speech_plan_workspace import (
    SEGMENT_CHANGED_MESSAGE,
    SEGMENTS_CHANGED_MESSAGE,
)
from pandrator.web.workflow_generation_finalization import finalize_run_audio_verification


@pytest.fixture
def case():
    from tests.test_web_generation_regeneration import GenerationRegenerationTests

    value = GenerationRegenerationTests()
    value.setUp()
    try:
        yield value
    finally:
        value.tearDown()


def listing(case) -> dict[str, Any]:
    response = case.client.get(
        f"/api/v1/sessions/{case.session_id}/generation-segments"
    )
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def items(case) -> list[dict[str, Any]]:
    return listing(case)["items"]


def viewed(plan_revision_id: str | None) -> str:
    return "" if plan_revision_id is None else f"?plan_revision_id={plan_revision_id}"


def single(case, item: dict[str, Any], text: str, plan_revision_id: str | None = None):
    return case.client.patch(
        f"/api/v1/generation-segments/{item['id']}{viewed(plan_revision_id)}",
        json={"text": text},
        headers={**case.headers, "If-Match": f'"{item["revision"]}"'},
    )


def batch(case, updates: list[dict[str, Any]], plan_revision_id: str | None = None):
    return case.client.patch(
        f"/api/v1/sessions/{case.session_id}/generation-segments{viewed(plan_revision_id)}",
        json={"updates": updates},
        headers=case.headers,
    )


def update(item: dict[str, Any], text: str) -> dict[str, Any]:
    return {"id": item["id"], "revision": item["revision"], "changes": {"text": text}}


def add_revision(case) -> tuple[str, str]:
    """Create a second plan revision; return (the older, the active) revision."""

    historical = listing(case)["plan_revision_id"]
    response = case.client.post(
        f"/api/v1/sessions/{case.session_id}/generation-plan",
        json={"segments": [{"text": "One"}, {"text": "Two"}, {"text": "Three"}]},
        headers=case.headers,
    )
    assert response.status_code == 201, response.get_json()
    active = listing(case)["plan_revision_id"]
    assert active != historical
    return historical, active


def test_the_single_route_carries_the_revision_the_edit_is_made_through(case) -> None:
    item = items(case)[0]
    response = single(case, item, "Edited while viewing it.", listing(case)["plan_revision_id"])
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["text"] == "Edited while viewing it."


def test_the_single_route_edits_the_same_without_the_parameter(case) -> None:
    item = items(case)[0]
    response = single(case, item, "Edited without naming it.")
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["text"] == "Edited without naming it."


def test_the_single_route_refuses_a_block_the_named_revision_does_not_list(case) -> None:
    historical, _active = add_revision(case)
    item = items(case)[0]
    response = single(case, item, "Written to the wrong plan.", historical)

    assert response.status_code == 409, response.get_json()
    error = response.get_json()["error"]
    assert (error["code"], error["message"]) == ("revision_conflict", SEGMENT_CHANGED_MESSAGE)
    assert items(case)[0]["text"] == item["text"]


def test_the_batch_route_carries_the_revision_the_edits_are_made_through(case) -> None:
    first, second = items(case)[:2]
    response = batch(
        case,
        [update(first, "Edited one."), update(second, "Edited two.")],
        listing(case)["plan_revision_id"],
    )
    assert response.status_code == 200, response.get_json()
    assert [item["text"] for item in response.get_json()["items"]] == [
        "Edited one.",
        "Edited two.",
    ]


def test_the_batch_route_edits_the_same_without_the_parameter(case) -> None:
    (first,) = items(case)[:1]
    response = batch(case, [update(first, "Edited without naming it.")])
    assert response.status_code == 200, response.get_json()


def test_the_batch_route_refuses_blocks_the_named_revision_does_not_list(case) -> None:
    historical, _active = add_revision(case)
    first, second = items(case)[:2]
    response = batch(
        case,
        [update(first, "Written to the wrong plan."), update(second, "Also unwritten.")],
        historical,
    )

    assert response.status_code == 409, response.get_json()
    error = response.get_json()["error"]
    assert (error["code"], error["message"]) == ("revision_conflict", SEGMENTS_CHANGED_MESSAGE)
    assert [item["text"] for item in items(case)[:2]] == [first["text"], second["text"]]


@pytest.mark.parametrize("route", ["single", "batch"])
def test_an_empty_plan_revision_is_a_validation_error(case, route: str) -> None:
    item = items(case)[0]
    response = (
        case.client.patch(
            f"/api/v1/generation-segments/{item['id']}?plan_revision_id=",
            json={"text": "Empty revision."},
            headers={**case.headers, "If-Match": f'"{item["revision"]}"'},
        )
        if route == "single"
        else batch(case, [update(item, "Empty revision.")], "")
    )

    assert response.status_code == 422, response.get_json()
    assert response.get_json()["error"]["code"] == "validation_error"


@contextmanager
def block_loads(database, block_id: str) -> Iterator[list[list[Any]]]:
    """The bound parameters of each statement that loads this block."""

    captured: list[list[Any]] = []

    def capture(_connection, _cursor, statement, parameters, _context, _many) -> None:
        if "generation_revision_blocks" not in statement.lower():
            return
        values = (
            list(parameters.values())
            if isinstance(parameters, dict)
            else list(parameters or ())
        )
        if block_id in values:
            captured.append(values)

    event.listen(database.engine, "before_cursor_execute", capture)
    try:
        yield captured
    finally:
        event.remove(database.engine, "before_cursor_execute", capture)


def test_run_verification_marks_the_block_the_runs_revision_lists(case) -> None:
    from pandrator.web.projects.identity import session_project

    block_id = case.segment_ids[0]
    run_revision_id = listing(case)["plan_revision_id"]
    with case.database.immediate_session() as session:
        block = plan_blocks.block_in_revision(session, run_revision_id, block_id)
        assert block is not None
        # A second revision lists the same block; a bare ID now resolves to it.
        plan = session.get(m.GenerationPlan, block.plan_id)
        second = m.GenerationPlanRevision(
            plan_id=plan.id, revision_number=2, content_hash="second"
        )
        session.add(second)
        session.flush()
        session.execute(
            insert(m.generation_revision_blocks_table).values(
                revision_id=second.id,
                block_id=block_id,
                ordinal=block.ordinal,
                alignment_group=block.alignment_group,
                removed=False,
            )
        )
        plan.active_revision_id = second.id
        active_revision_id = second.id
        run = m.GenerationRun(session_id=case.session_id, plan_revision_id=run_revision_id)
        session.add(run)
        session.flush()
        run_id = run.id
        project = session_project(session, case.session_id)
        artifact = m.Artifact(
            workspace_id=project.workspace_id,
            project_id=project.id,
            session_id=case.session_id,
            kind="audio",
            relative_path=f"verification/{block_id}.wav",
            metadata_json={
                "audio_verification": {"mode": "signal", "status": "passed"}
            },
        )
        session.add(artifact)
        session.flush()
        session.add(
            m.AudioTake(
                generation_segment_id=block_id,
                generation_run_id=run_id,
                artifact_id=artifact.id,
                kind="tts",
                status="completed",
                is_active=True,
            )
        )

    with block_loads(case.database, block_id) as loads:
        marked = finalize_run_audio_verification(
            case.database,
            run_id,
            find_outliers=lambda _values: {0: {"run_rms_delta_db": 1.0}},
            add_warning=lambda verification, _detail: verification,
        )

    assert marked == 1
    assert loads, "the run verification did not load the block"
    assert all(
        run_revision_id in values and active_revision_id not in values
        for values in loads
    ), loads
    with case.database.snapshot_session() as session:
        stored = plan_blocks.block_in_revision(session, run_revision_id, block_id)
        assert stored is not None and stored.marked is True
