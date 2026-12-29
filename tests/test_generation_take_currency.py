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
