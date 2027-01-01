"""A setting that can have no effect is refused, or named in the answer."""

from typing import get_args

import pytest

from pandrator.web.db.models import SessionSetting
from pandrator.web.settings.parameter_definitions import PARAMETER_DEFINITIONS
from pandrator.web.settings.setting_values import check_setting_values
from pandrator.web.settings.settings_policy import SETTING_SECTIONS
from pandrator_mcp.schemas import sessions as mcp_sessions
from tests.test_project_space import client as client  # noqa: F401
from tests.test_project_space import library as library  # noqa: F401

WRONG = [
    ("audio", {"sentence_silence_ms": "long"}, "0 to 10000"),
    ("audio", {"fade_enabled": "no"}, "true or false"),
    ("subtitles", {"max_lines": 9}, "at most 3"),
    ("output", {"subtitle_selection": "both"}, "one of auto, source"),
    ("correction", {"model_name": 7}, "text"),
]


def _project(client, library, section, value, *, method="patch"):  # noqa: F811
    address = f"/api/v1/sessions/{library.film.id}/settings/{section}"
    revision = client.get(address).get_json()["revision"]
    return getattr(client, method)(
        address, json={"value": value}, headers={"If-Match": f'"{revision}"'}
    )


def _default(client, section, value):  # noqa: F811
    return client.put(
        f"/api/v1/settings/defaults.{section}", json={"value": value}, headers={"If-Match": "0"}
    )


def _stored(library):  # noqa: F811
    with library.database.session() as session:
        return {row.section: row.value_json for row in session.query(SessionSetting)}


@pytest.mark.parametrize(("section", "value", "says"), WRONG)
def test_what_can_have_no_effect_is_refused_everywhere(library, client, section, value, says):  # noqa: F811
    stored = _stored(library)
    for answer in (
        _project(client, library, section, value),
        _project(client, library, section, value, method="put"),
        _default(client, section, value),
    ):
        assert answer.status_code == 422, answer.get_json()
        assert says in answer.get_json()["error"]["message"]
    assert _stored(library) == stored


def test_a_section_of_the_defaults_is_an_object(library, client):  # noqa: F811
    answer = _default(client, "correction", "yes")
    assert answer.status_code == 422 and "object" in answer.get_json()["error"]["message"]


def test_every_default_passes_its_own_check():
    for section, settings in PARAMETER_DEFINITIONS.items():
        check_setting_values(section, {name: item["default"] for name, item in settings.items()})


def test_what_an_earlier_version_stored_can_stay(library, client):  # noqa: F811
    old = {"max_sentence_lenght": 90, "llm_tts_batch_size": 500}
    with library.database.session() as session:
        session.add(
            SessionSetting(
                session_id=library.film.id, section="text", value_json=dict(old), revision=1
            )
        )
        session.commit()

    kept = _project(client, library, "text", {"speech_optimization_mode": "flexible"})
    assert kept.status_code == 200, kept.get_json()
    assert kept.get_json()["override"] == {**old, "speech_optimization_mode": "flexible"}
    changed = _project(client, library, "text", {"llm_tts_batch_size": 600})
    assert changed.status_code == 422


def test_a_name_nobody_described_is_stored_and_named(library, client):  # noqa: F811
    answer = _project(client, library, "tts", {"sped": 2.0, "warmth_of_mine": 3, "speed": 1.1})
    assert answer.status_code == 200, answer.get_json()
    assert answer.get_json()["unlisted"] == [
        {"name": "sped", "did_you_mean": "speed"},
        {"name": "warmth_of_mine", "did_you_mean": None},
    ]
    for value in ({"speed": 1.2}, {"tts_service": "XTTS"}):
        assert "unlisted" not in _project(client, library, "tts", value).get_json()
    default = _default(client, "audio", {"sentence_silence": 900})
    assert default.get_json()["unlisted"] == [
        {"name": "sentence_silence", "did_you_mean": "sentence_silence_ms"}
    ]


def test_assistants_reach_every_section():
    assert set(get_args(mcp_sessions._SETTING_SECTIONS)) == set(SETTING_SECTIONS)


def test_a_project_is_found_by_any_letters(library, client):  # noqa: F811
    library.sessions.create("Żółw i Łódź")
    library.sessions.create("100% sure_thing")

    def found(words):
        answer = client.get("/api/v1/sessions", query_string={"q": words}).get_json()
        return [item["name"] for item in answer["items"]]

    assert found("żółw") == found("ŁÓDŹ") == ["Żółw i Łódź"]
    assert found("0% s") == found("E_T") == ["100% sure_thing"]
    assert found("a_b") == [] and found("%") == ["100% sure_thing"]
