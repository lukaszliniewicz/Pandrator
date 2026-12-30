"""Failure reads stay bounded and a failed recording does not lock an open edit."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from sqlalchemy import event

from pandrator.logic import tts_handler
from pandrator.web.generation.generation_failure_reads import classify_failures
from pandrator.web.jobs.jobs import Worker
from pandrator.web.providers.tts_providers import TtsCapabilities
from tests import test_generation_edit_audio as edit_audio
from tests.test_generation_edit_audio import execute, page


@pytest.fixture
def case():
    yield from edit_audio.case.__wrapped__()


def _count_statements(database, entries):
    statements = []

    def before(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    event.listen(database.engine, "before_cursor_execute", before)
    try:
        with database.session() as session:
            classify_failures(session, entries)
    finally:
        event.remove(database.engine, "before_cursor_execute", before)
    return len(statements)


def test_three_and_three_hundred_failures_take_the_same_number_of_statements(case):
    def entries(count):
        return [
            {
                "segment_id": f"segment-{index:04d}",
                "ordinal": index,
                "reason": "provider_error",
                "message": "Provider declined the text.",
                "run_id": "run-1",
                "content_hash": "hash",
                "attempt_at": "2026-12-29T10:00:00+00:00",
            }
            for index in range(count)
        ]

    few = _count_statements(case.database, entries(3))
    many = _count_statements(case.database, entries(300))
    assert few == many


def test_a_failed_recording_does_not_invalidate_an_open_edit(case):
    started = case._start()
    execute(case, started)
    first = page(case)["items"][0]
    revision_they_have_open = first["revision"]

    case._start(
        operation="regenerate",
        segment_ids=[first["id"]],
        speech_plan_revision_id=page(case)["plan_revision_id"],
    )
    handlers = case.app.extensions["pandrator"]["workflow_handlers"]
    worker = Worker(
        case.app.extensions["pandrator"]["jobs"],
        "failing-regen",
        {"generation.run": handlers.handlers()["generation.run"]},
    )

    def refuse(*_a, **_k):
        raise tts_handler.TtsGenerationError(
            "Provider declined this sentence.",
            retryable=False,
            reason="content_refused",
        )

    with (
        patch.object(handlers.tts_providers, "synthesize", side_effect=refuse),
        patch.object(
            handlers.tts_providers,
            "synthesis_capabilities",
            return_value=TtsCapabilities(batch_synthesis=False, streaming_batch=False),
        ),
    ):
        assert worker.run_once()

    # A failed recording does not bump the passage's revision.
    after_failure = page(case)["items"][0]
    assert after_failure["revision"] == revision_they_have_open
    assert after_failure["failure"] is not None
    assert after_failure["failure"]["kept_previous"] is True

    # Their edit, sent with the revision they had open, goes through and clears
    # the standing failure by changed content hash.
    edited = case.client.patch(
        f"/api/v1/generation-segments/{first['id']}",
        json={"text": "Edited while the new recording failed"},
        headers={**case.headers, "If-Match": f'"{revision_they_have_open}"'},
    )
    assert edited.status_code == 200, edited.get_json()
    assert page(case)["items"][0]["failure"] is None
