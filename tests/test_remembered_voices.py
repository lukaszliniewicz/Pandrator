"""The voices of the services are there at once, and changes reach them soon."""

from __future__ import annotations

import threading

import pytest

from pandrator.web.voices.remembered_voices import KEPT, RememberedVoices, ServiceVoices
from pandrator.web.voices.voice_catalog import ServiceOffer, catalog_entries, service_voice_entries

PATIENCE = 30


def _offer(*voices: str, available: bool = True, asked: str = "10:00") -> ServiceVoices:
    offer = ServiceOffer(
        [
            {
                "id": "speaker",
                "name": "Speaker",
                "available": available,
                "health_checked_at": asked,
                "models": ["one"],
                "default_model": "one",
                "voices": list(voices),
                "catalogue": {"source": "runtime", "checked_at": asked},
            }
        ]
    )
    return ServiceVoices(offer, service_voice_entries(offer))


def _names(voices: ServiceVoices) -> list[str]:
    return [entry["name"] for entry in voices.entries]


@pytest.fixture
def remembered():
    memory = RememberedVoices(pause_seconds=0.01)
    yield memory
    memory.close()


def _read(remembered, *names, look=None, key="here", told=pytest.fail):
    return _names(
        remembered.read(key, lambda: _offer(*names), look or (lambda: _offer(*names)), told)
    )


def test_an_answer_does_not_wait_for_the_look_and_a_change_is_told(remembered):
    told, go_on = threading.Event(), threading.Event()

    def slowly():
        assert go_on.wait(PATIENCE)
        return _offer("Ada", "Bea")

    for _ in range(3):
        assert _read(remembered, "Ada", look=slowly, told=told.set) == ["Ada"]
    assert not told.is_set()
    go_on.set()
    assert told.wait(PATIENCE)
    assert _read(remembered, "Ada", look=slowly, told=told.set) == ["Ada", "Bea"]


def test_a_question_during_a_look_is_followed_by_another_look(remembered):
    """The look may have passed already what has changed since it began."""

    looks, told = [], threading.Event()
    within, go_on = threading.Event(), threading.Event()

    def look():
        looks.append(len(looks))
        if len(looks) == 1:
            within.set()
            assert go_on.wait(PATIENCE)
            return _offer("Ada")
        return _offer("Ada", "Bea")

    _read(remembered, "Ada", look=look, told=told.set)
    assert within.wait(PATIENCE)
    _read(remembered, "Ada", look=look, told=told.set)
    go_on.set()
    assert told.wait(PATIENCE)
    assert len(looks) == 2


def test_a_change_is_told_although_others_have_pushed_the_answer_out(remembered):
    told, go_on = threading.Event(), threading.Event()

    def slowly():
        assert go_on.wait(PATIENCE)
        return _offer("Bea")

    _read(remembered, "Ada", look=slowly, told=told.set)
    for number in range(KEPT):
        _read(remembered, "Ada", key=number)
    assert "here" not in remembered._kept
    go_on.set()
    assert told.wait(PATIENCE)


def test_the_time_of_an_answer_is_no_change_and_a_service_that_ended_is_one():
    assert _offer("Ada").digest == _offer("Ada", asked="11:00").digest
    assert _offer("Ada").digest != _offer("Ada", available=False).digest


def test_a_look_that_fails_leaves_the_last_answer(remembered, caplog):
    failed = threading.Event()

    def fail():
        failed.set()
        raise RuntimeError("the Manager does not answer")

    _read(remembered, "Ada", look=fail)
    assert failed.wait(PATIENCE)
    for thread in list(remembered._threads):
        thread.join(PATIENCE)
    told = threading.Event()
    assert _read(remembered, "Nobody", look=lambda: _offer("Bea"), told=told.set) == ["Ada"]
    assert told.wait(PATIENCE)


def test_each_workspace_and_each_state_of_the_settings_has_its_own(remembered):
    for number in range(KEPT + 2):
        assert _read(remembered, str(number), key=number) == [str(number)]
    assert len(remembered._kept) == KEPT


def test_nothing_is_remembered_where_nothing_may_run_in_the_background():
    memory = RememberedVoices(looks_again=False)
    for name in ("Ada", "Bea"):
        assert _read(memory, name, look=pytest.fail) == [name]


def test_what_a_workspace_adds_does_not_reach_the_shared_voices():
    shared = _offer("Ada", "Bea")
    key = shared.entries[0]["key"]
    mine = catalog_entries(
        [],
        {"previews": [{"service_id": "speaker", "model": "one", "voice": "Ada", "artifact_id": 7}]},
        [{"id": "c", "name": "Warm", "members": [{"key": key}]}],
        {key: {"name": "Aunt Ada", "description": "", "revision": 3}},
        offer=shared.offer,
        service_voices=shared.entries,
    )
    assert [entry["name"] for entry in mine] == ["Aunt Ada", "Bea"]
    assert mine[0]["collections"] == [{"id": "c", "name": "Warm"}]
    assert (mine[0]["preview_artifact_id"], mine[0]["revision"]) == (7, 3)
    assert _names(shared) == ["Ada", "Bea"]
    assert shared.digest == _offer("Ada", "Bea").digest
    assert mine[1] is shared.entries[1]
