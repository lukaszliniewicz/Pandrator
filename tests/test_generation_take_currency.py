"""A take that speaks older words is marked, in the passage and the summary."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from pandrator.web.generation_summary import get_generation_summary
from pandrator.web.models import Artifact, AudioTake
from tests import test_generation_edit_audio as edit_audio
from tests.test_generation_edit_audio import edit, execute, page


@pytest.fixture
def case():
    yield from edit_audio.case.__wrapped__()


def test_a_corrected_passage_marks_its_take_until_a_new_one_is_made(case):
    started = case._start()
    execute(case, started)
    sid = case.session_id
    items = page(case)["items"]
    assert all(
        take["is_current"]
        for item in items
        for take in item["takes"]
        if take["is_active"]
    )
    assert get_generation_summary(case.database, sid)["changed_after_recording"] == 0

    edited = edit(case, 0, "Corrected words")
    items = page(case)["items"]
    assert items[0]["status"] == "stale"
    assert [take["is_current"] for take in items[0]["takes"] if take["is_active"]] == [False]
    assert get_generation_summary(case.database, sid)["changed_after_recording"] == 1
    # The notice before an export reads it from this answer.
    summary = case.client.get(f"/api/v1/sessions/{sid}/generation/summary")
    assert summary.get_json()["changed_after_recording"] == 1

    # Choosing the older take does not make it current again.
    stale_take_id = items[0]["takes"][0]["id"]
    chosen = case.client.post(
        f"/api/v1/generation-segments/{edited['id']}/takes/{stale_take_id}/select",
        headers={**case.headers, "If-Match": f'"{items[0]["revision"]}"'},
    )
    assert chosen.status_code == 200, chosen.get_json()
    items = page(case)["items"]
    assert items[0]["status"] == "stale"
    assert [take["is_current"] for take in items[0]["takes"] if take["is_active"]] == [False]
    assert get_generation_summary(case.database, sid)["changed_after_recording"] == 1

    regenerate = case._start(
        operation="regenerate",
        segment_ids=[edited["id"]],
        speech_plan_revision_id=page(case)["plan_revision_id"],
    )
    execute(case, regenerate, [edited["id"]], "regenerate")
    items = page(case)["items"]
    assert items[0]["status"] == "completed"
    assert [take["is_current"] for take in items[0]["takes"] if take["is_active"]] == [True]
    assert get_generation_summary(case.database, sid)["changed_after_recording"] == 0


def test_a_take_without_recorded_words_counts_as_current(case):
    started = case._start()
    execute(case, started)
    with case.database.immediate_session() as session:
        take = session.scalar(select(AudioTake).where(AudioTake.is_active.is_(True)))
        artifact = session.get(Artifact, take.artifact_id)
        artifact.metadata_json = {"kind": "tts"}
    items = page(case)["items"]
    active = [take for take in items[0]["takes"] if take["is_active"]]
    assert active[0]["is_current"] is True


def _patch(case, ordinal, **changes):
    item = page(case)["items"][ordinal]
    response = case.client.patch(
        f"/api/v1/generation-segments/{item['id']}",
        json=changes,
        headers={**case.headers, "If-Match": f'"{item["revision"]}"'},
    )
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def _currency(case):
    item = page(case)["items"][0]
    return (
        item["status"],
        [take["is_current"] for take in item["takes"] if take["is_active"]],
        get_generation_summary(case.database, case.session_id)["changed_after_recording"],
    )


def test_another_voice_does_not_make_a_recording_speak_older_words(case):
    execute(case, case._start())

    _patch(case, 0, voice="another-voice")

    assert _currency(case) == ("stale", [True], 0)


def test_a_cleared_spoken_form_does_not_leave_its_recording_current(case):
    execute(case, case._start())
    _patch(case, 0, optimized_text="Something else is spoken")
    edited = page(case)["items"][0]
    again = case._start(
        operation="regenerate",
        segment_ids=[edited["id"]],
        speech_plan_revision_id=page(case)["plan_revision_id"],
    )
    execute(case, again, [edited["id"]], "regenerate")
    assert _currency(case) == ("completed", [True], 0)

    _patch(case, 0, optimized_text=None)
    item = page(case)["items"][0]
    spoken_take = next(t for t in item["takes"] if t["is_active"])
    chosen = case.client.post(
        f"/api/v1/generation-segments/{item['id']}/takes/{spoken_take['id']}/select",
        headers={**case.headers, "If-Match": f'"{item["revision"]}"'},
    )
    assert chosen.status_code == 200, chosen.get_json()

    assert _currency(case) == ("stale", [False], 1)


def test_one_passage_edited_alone_keeps_a_recording_that_speaks_its_words(case):
    execute(case, case._start())
    with case.database.immediate_session() as session:
        take = session.scalar(
            select(AudioTake).where(
                AudioTake.generation_segment_id == case.segment_ids[0],
                AudioTake.is_active.is_(True),
            )
        )
        artifact = session.get(Artifact, take.artifact_id)
        artifact.metadata_json = {**artifact.metadata_json, "synthesized_text": "Said so"}

    _patch(case, 0, optimized_text="Said so")

    assert _currency(case) == ("completed", [True], 0)
