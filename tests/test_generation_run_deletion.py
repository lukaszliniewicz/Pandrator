"""Deleting or cancelling a run leaves the recordings a person chose alone."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from pandrator.web import plan_blocks
from pandrator.web.api import create_app
from pandrator.web.auth import BootstrapTokenStore
from pandrator.web.model_base import utcnow
from pandrator.web.models import (
    AudioTake,
    GenerationPlan,
    GenerationRun,
    Job,
    OutputAssembly,
)


@pytest.fixture
def book(tmp_path):
    bootstrap = BootstrapTokenStore()
    token = bootstrap.issue()
    app = create_app(data_root=tmp_path, testing=True, bootstrap_tokens=bootstrap)
    client = app.test_client()
    headers = {
        "X-CSRF-Token": client.post(
            "/api/v1/auth/bootstrap", json={"token": token}
        ).get_json()["csrf_token"]
    }
    services = app.extensions["pandrator"]
    session_id = client.post(
        "/api/v1/sessions",
        json={"name": "Runs", "workflow_kind": "audiobook"},
        headers=headers,
    ).get_json()["id"]
    client.post(
        f"/api/v1/sessions/{session_id}/generation-plan",
        json={"segments": [{"text": "One."}, {"text": "Two."}]},
        headers=headers,
    )
    items = client.get(
        f"/api/v1/sessions/{session_id}/generation-segments"
    ).get_json()["items"]
    yield SimpleNamespace(
        client=client,
        headers=headers,
        services=services,
        database=services["database"],
        session_id=session_id,
        block_ids=[item["id"] for item in items],
        runs=0,
    )
    services["database"].dispose()


def add_run(
    book: SimpleNamespace,
    status: str = "completed",
    result: dict[str, Any] | None = None,
) -> str:
    """A run whose own job has finished, as it is after a pause or its end."""

    book.runs += 1
    with book.database.session() as session:
        plan = session.query(GenerationPlan).filter_by(session_id=book.session_id).one()
        run = GenerationRun(
            session_id=book.session_id,
            plan_revision_id=plan.active_revision_id,
            sequence_number=book.runs,
            operation="generate",
            status=status,
            pause_requested=status == "paused",
            settings_snapshot_json={},
            settings_hash="x",
        )
        session.add(run)
        session.flush()
        job = book.services["jobs"].enqueue_in_session(
            session,
            "generation.run",
            {"generation_run_id": run.id},
            session_id=book.session_id,
        )
        job.status = "succeeded"
        job.result_json = result or {"generation_run_id": run.id, "status": status}
        run.job_id = job.id
        return run.id


def add_take(
    book: SimpleNamespace, run_id: str, block_id: str, *, status: str = "completed"
) -> str:
    """A new recording of the block, selected as a generation run selects it."""

    paths = book.services["artifacts"].paths
    with book.database.session() as session:
        earlier = session.query(AudioTake).filter_by(generation_segment_id=block_id).all()
        for take in earlier:
            take.is_active = False
        path = paths.artifacts / f"{block_id}-{len(earlier)}.wav"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"RIFF" + block_id.encode() + bytes([len(earlier)]))
        artifact = book.services["artifacts"].register_in_session(
            session, path, kind="audio", role="audio_take", session_id=book.session_id
        )
        take = AudioTake(
            generation_segment_id=block_id,
            generation_run_id=run_id,
            artifact_id=artifact.id,
            status=status,
            is_active=True,
            created_at=utcnow() + timedelta(seconds=len(earlier)),
        )
        session.add(take)
        block = plan_blocks.block_by_id(session, block_id)
        assert block is not None
        block.status = "completed"
        session.flush()
        return take.id


def add_assembly(
    book: SimpleNamespace, *, run_id: str | None = None, status: str = "completed"
) -> str:
    with book.database.session() as session:
        assembly = OutputAssembly(
            session_id=book.session_id, generation_run_id=run_id, status=status
        )
        session.add(assembly)
        session.flush()
        return assembly.id


def choose(book: SimpleNamespace, block_id: str, take_id: str) -> None:
    with book.database.session() as session:
        block = plan_blocks.block_by_id(session, block_id)
        assert block is not None
        revision = block.revision
    response = book.client.post(
        f"/api/v1/generation-segments/{block_id}/takes/{take_id}/select",
        headers={**book.headers, "If-Match": str(revision)},
    )
    assert response.status_code == 200, response.get_json()


def delete(book: SimpleNamespace, run_id: str):
    return book.client.delete(f"/api/v1/generation-runs/{run_id}", headers=book.headers)


def selection(book: SimpleNamespace, block_id: str) -> tuple[list[str], str]:
    with book.database.session() as session:
        takes = session.query(AudioTake).filter_by(
            generation_segment_id=block_id, is_active=True
        )
        block = plan_blocks.block_by_id(session, block_id)
        assert block is not None
        return [take.id for take in takes], block.status


def assembly_status(book: SimpleNamespace, assembly_id: str) -> str | None:
    with book.database.session() as session:
        assembly = session.get(OutputAssembly, assembly_id)
        return assembly.status if assembly is not None else None


def test_deleting_the_run_of_an_unused_take_keeps_the_chosen_one(book) -> None:
    block_id = book.block_ids[0]
    runs = [add_run(book) for _ in range(3)]
    takes = [add_take(book, run_id, block_id) for run_id in runs]
    choose(book, block_id, takes[0])
    assembly_id = add_assembly(book)

    assert delete(book, runs[1]).status_code == 204

    assert selection(book, block_id) == ([takes[0]], "completed")
    assert assembly_status(book, assembly_id) == "completed"


def test_deleting_the_run_of_the_chosen_take_selects_the_newest_usable_one(book) -> None:
    block_id, other_id = book.block_ids
    runs = [add_run(book) for _ in range(3)]
    usable = add_take(book, runs[0], block_id)
    add_take(book, runs[1], block_id, status="stale")
    add_take(book, runs[2], block_id)
    other = add_take(book, runs[0], other_id)
    assembly_id = add_assembly(book)

    assert delete(book, runs[2]).status_code == 204

    # The stale recording is newer, but it does not say what the block says.
    assert selection(book, block_id) == ([usable], "completed")
    assert selection(book, other_id) == ([other], "completed")
    assert assembly_status(book, assembly_id) == "stale"

    # Nothing is left once the last run with a usable take has gone.
    assert delete(book, runs[0]).status_code == 204
    assert selection(book, block_id) == ([], "ready")
    assert selection(book, other_id) == ([], "ready")


@pytest.mark.parametrize("work", ["assembly", "repair"])
def test_a_run_that_queued_work_needs_is_not_deleted(book, work) -> None:
    block_id = book.block_ids[0]
    run_id = add_run(book)
    take_id = add_take(book, run_id, block_id)
    if work == "assembly":
        assembly_id = add_assembly(book, run_id=run_id, status="queued")
        kind, payload = "generation.assemble", {"output_assembly_id": assembly_id}
    else:
        kind = "generation.repair-existing"
        payload = {"session_id": book.session_id, "generation_run_id": run_id}
    with book.database.session() as session:
        job_id = (
            book.services["jobs"]
            .enqueue_in_session(session, kind, payload, session_id=book.session_id)
            .id
        )

    refused = delete(book, run_id)

    assert refused.status_code == 409
    assert "Queued or running work still needs this run" in str(refused.get_json())
    assert selection(book, block_id) == ([take_id], "completed")

    with book.database.session() as session:
        session.get(Job, job_id).status = "canceled"
    assert delete(book, run_id).status_code == 204


@pytest.mark.parametrize(
    ("status", "result", "expected"),
    [
        ("paused", None, "canceled"),
        ("paused", {"status": "paused", "remaining": 1}, "canceled"),
        # Paused in the timing check, after the last block had its audio.
        ("paused", {"status": "completed", "remaining": 0}, "completed"),
        ("partial", None, "partial"),
        ("failed", None, "failed"),
        ("canceled", None, "canceled"),
    ],
)
def test_cancelling_a_run_that_has_stopped_never_reports_it_finished(
    book, status, result, expected
) -> None:
    run_id = add_run(book, status, result)

    response = book.client.post(
        f"/api/v1/generation-runs/{run_id}/cancel", headers=book.headers
    )

    assert response.status_code == 202
    assert response.get_json()["status"] == expected
    with book.database.session() as session:
        run = session.get(GenerationRun, run_id)
        assert run.status == expected
        assert not run.pause_requested
        assert not run.cancel_requested
        assert session.get(Job, run.job_id).status == "succeeded"
