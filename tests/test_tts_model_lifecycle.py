"""OpenAI's retirement table lists the Speech aliases in the snapshot rows.

The unversioned ``gpt-4o-mini-tts`` alias is not a model with a lifecycle of its
own: OpenAI's deprecations table names it on the same line as
``gpt-4o-mini-tts-2025-03-20`` and ``gpt-4o-mini-tts-2025-12-15``, with one
shutdown date for all three. Recording it without that date told the catalogue
that a model still accepting requests today retires at no particular time.
"""

import unittest
from datetime import date
from unittest.mock import Mock, patch

import pytest
import requests

from pandrator.logic import tts_handler, tts_model_lifecycle
from pandrator.logic.tts_language_preflight import selected_tts_model_lifecycle
from pandrator.logic.tts_model_lifecycle import lifecycle_warning, model_lifecycle

OPENAI_SPEECH_ROW = (
    "gpt-4o-mini-tts",
    "gpt-4o-mini-tts-2025-03-20",
    "gpt-4o-mini-tts-2025-12-15",
)


@pytest.fixture(autouse=True)
def on(monkeypatch):
    """Fix the day: before every shutdown date, unless the test moves it."""

    def move(year, month, day):
        monkeypatch.setattr(tts_model_lifecycle, "_today", lambda: date(year, month, day))

    move(2026, 10, 13)
    return move


class OpenAiSpeechRowTests(unittest.TestCase):
    def _row(self):
        entries = {}
        for model_id in OPENAI_SPEECH_ROW:
            entry = model_lifecycle("openai", model_id)
            self.assertIsNotNone(entry, f"{model_id} is missing from the lifecycle table")
            entries[model_id] = entry
        return entries

    def test_unversioned_alias_carries_a_shutdown_date(self):
        alias = self._row()["gpt-4o-mini-tts"]
        self.assertEqual("deprecated", alias["status"])
        self.assertEqual("2027-01-06", alias["shutdown_date"])

    def test_the_whole_row_agrees_with_the_alias(self):
        row = self._row()
        alias = row["gpt-4o-mini-tts"]
        for model_id, entry in row.items():
            with self.subTest(model_id=model_id):
                self.assertEqual(alias["shutdown_date"], entry["shutdown_date"])
                self.assertEqual(alias["source_url"], entry["source_url"])
                self.assertEqual(
                    alias["replacement_model_ids"], entry["replacement_model_ids"]
                )
                self.assertEqual(alias["migration_kind"], entry["migration_kind"])

    def test_the_lookup_returns_a_copy(self):
        alias = model_lifecycle("openai", "gpt-4o-mini-tts")
        alias["shutdown_date"] = "1999-01-01"
        self.assertEqual(
            "2027-01-06", model_lifecycle("openai", "gpt-4o-mini-tts")["shutdown_date"]
        )


@pytest.mark.parametrize(
    ("day", "status"), [((2027, 1, 5), "deprecated"), ((2027, 1, 6), "shut_down")]
)
def test_a_model_is_shut_down_from_the_providers_date_on(on, day, status):
    on(*day)
    lifecycle = model_lifecycle("openai", "tts-1")
    assert lifecycle is not None
    assert lifecycle["status"] == status


def test_a_model_without_a_date_stays_deprecated_and_has_no_warning(on):
    on(2030, 1, 1)
    lifecycle = model_lifecycle("elevenlabs", "eleven_turbo_v2")
    assert lifecycle is not None
    assert lifecycle["status"] == "deprecated"
    assert lifecycle_warning(lifecycle) is None


def test_the_warning_names_the_date_and_what_the_provider_offers(on):
    openai = lifecycle_warning(model_lifecycle("openai", "gpt-4o-mini-tts"))
    assert openai is not None
    assert openai.startswith("OpenAI will shut gpt-4o-mini-tts down on 6 January 2027.")
    assert "word for word" in openai
    assert "gpt-realtime" not in openai
    on(2026, 12, 22)
    google = lifecycle_warning(model_lifecycle("gemini", "gemini-2.5-pro-preview-tts"))
    assert google is not None
    assert "Google will shut gemini-2.5-pro-preview-tts down on 30 January 2027 at the earliest." in google
    assert "Google suggests gemini-3.8-flash-tts or gemini-3.8-flash-lite-tts." in google


@pytest.mark.parametrize(
    ("settings", "model"),
    [
        ({"service": "OpenAI", "model": "tts-1"}, "tts-1"),
        # No model chosen: the run would request the service's default.
        ({"service": "openai"}, "gpt-4o-mini-tts"),
        # The Gemini API route sends this name as the preview model.
        (
            {"service": "gemini", "model": "gemini-2.5-flash-tts"},
            "gemini-2.5-flash-preview-tts",
        ),
        ({"service": "vertex_ai", "model": "gemini-2.5-flash-tts"}, "gemini-2.5-flash-tts"),
        ({"service": "vertex_ai", "model": "gemini-3.8-flash-tts"}, None),
        ({"service": "kokoro", "model": "tts-1"}, None),
        (
            {
                "service": "OpenAI",
                "model": "tts-1",
                "provider_configs": [
                    {"id": "openai", "name": "OpenAI", "api_base": "http://127.0.0.1:8880/v1"}
                ],
            },
            None,
        ),
        # Synthesis does not read this address for OpenAI: the request goes to OpenAI.
        (
            {
                "service": "OpenAI",
                "model": "tts-1",
                "use_external_server": True,
                "external_server_url": "http://127.0.0.1:8880/v1",
            },
            "tts-1",
        ),
        (
            {
                "service": "OpenAI",
                "model": "tts-1",
                "provider_configs": [
                    {"id": "openai", "name": "OpenAI", "api_base": "https://eu.api.openai.com/v1"}
                ],
            },
            "tts-1",
        ),
        (
            {
                "service": "mine",
                "model": "tts-1",
                "provider_configs": [
                    {"id": "mine", "name": "Mine", "api_base": "https://api.openai.com/v1"}
                ],
            },
            "tts-1",
        ),
        (
            {
                "service": "mine",
                "model": "tts-1",
                "provider_configs": [
                    {"id": "mine", "name": "Mine", "api_base": "https://api.openai.com.example/v1"}
                ],
            },
            None,
        ),
        # A whole address as the speech path replaces the service's own.
        (
            {
                "service": "OpenAI",
                "model": "tts-1",
                "provider_configs": [
                    {
                        "id": "openai",
                        "name": "OpenAI",
                        "direct_http": True,
                        "speech_path": "http://127.0.0.1:8880/v1/audio/speech",
                    }
                ],
            },
            None,
        ),
        # Gemini's own route does not read a speech path.
        (
            {
                "service": "gemini",
                "model": "gemini-2.5-flash-tts",
                "provider_configs": [
                    {
                        "id": "gemini",
                        "name": "Google Gemini",
                        "speech_path": "http://127.0.0.1:8880/v1/audio/speech",
                    }
                ],
            },
            "gemini-2.5-flash-preview-tts",
        ),
        (
            {
                "service": "my-azure",
                "model": "gpt-4o-mini-tts",
                "provider_configs": [
                    {
                        "id": "my-azure",
                        "name": "My Azure",
                        "provider": "openai",
                        "api_base": "https://example.openai.azure.com/openai/v1",
                    }
                ],
            },
            None,
        ),
    ],
)
@pytest.mark.parametrize("cache", [None, {}], ids=["uncached", "cached"])
def test_only_the_providers_own_address_has_its_dates(settings, model, cache):
    lifecycle = selected_tts_model_lifecycle(settings, None if cache is None else {})
    assert (lifecycle or {}).get("model_id") == model


@pytest.mark.parametrize(
    ("day", "status_code", "settings", "explained"),
    [
        ((2027, 1, 7), 404, {}, True),
        ((2027, 1, 7), 400, {}, True),
        ((2027, 1, 7), 410, {}, True),
        ((2027, 1, 7), 401, {}, False),
        ((2027, 1, 5), 404, {}, False),
        (
            (2027, 1, 7),
            404,
            {
                "provider_configs": [
                    {"id": "openai", "name": "OpenAI", "api_base": "http://127.0.0.1:8880/v1"}
                ]
            },
            False,
        ),
    ],
)
def test_a_refused_request_says_when_the_model_was_shut_down(
    on, day, status_code, settings, explained
):
    on(*day)
    response = requests.Response()
    response.status_code = status_code
    response._content = b'{"error": {"message": "The model `tts-1` does not exist"}}'
    refusal = requests.HTTPError("refused", response=response)
    with (
        patch.object(
            tts_handler, "_request_openai_compatible_audio", Mock(side_effect=refusal)
        ) as request,
        pytest.raises(tts_handler.TtsGenerationError) as raised,
    ):
        tts_handler.text_to_audio(
            "One block.",
            {"service": "OpenAI", "model": "tts-1", "voice": "alloy", **settings},
            max_attempts=3,
        )
    assert request.call_count == 1
    message = str(raised.value)
    assert f"HTTP {status_code}" in message
    assert "does not exist" in message
    assert ("OpenAI's shutdown date for tts-1 was 6 January 2027" in message) is explained


@pytest.mark.parametrize(("day", "explained"), [((2027, 1, 29), False), ((2027, 1, 30), True)])
def test_a_refused_request_names_an_earliest_date_that_has_passed(on, day, explained):
    on(*day)
    response = requests.Response()
    response.status_code = 404
    response._content = b'{"error": {"message": "The model does not exist"}}'
    with (
        patch.object(
            tts_handler,
            "_request_openai_compatible_audio",
            Mock(side_effect=requests.HTTPError("refused", response=response)),
        ),
        pytest.raises(tts_handler.TtsGenerationError) as raised,
    ):
        tts_handler.text_to_audio(
            "One block.",
            {
                "service": tts_handler.GEMINI_SERVICE,
                "model": "gemini-2.5-flash-preview-tts",
                "xtts_model": "gemini-2.5-flash-preview-tts",
                "voice": "Kore",
            },
            max_attempts=1,
        )
    message = str(raised.value)
    assert "HTTP 404" in message
    assert ("it gave 30 January 2027 as the earliest date" in message) is explained


if __name__ == "__main__":
    unittest.main()


@pytest.mark.parametrize(
    ("day", "says"),
    [((2027, 1, 29), "at the earliest"), ((2027, 1, 30), "may have shut")],
)
def test_gemini_preview_tts_dates_are_the_earliest_possible(on, day, says):
    # Google lists 30 January 2027 as the earliest possible shutdown of these three
    # preview voices, which does not say that it happens then.
    on(*day)
    for model_id in (
        "gemini-2.5-flash-preview-tts",
        "gemini-2.5-pro-preview-tts",
        "gemini-3.1-flash-tts-preview",
    ):
        with_status = model_lifecycle("gemini", model_id)
        assert with_status is not None
        assert with_status["status"] == "deprecated"
        assert with_status["shutdown_date"] == "2027-01-30"
        assert with_status["shutdown_is_earliest"] is True
        warning = lifecycle_warning(with_status)
        assert warning is not None
        assert "30 January 2027" in warning
        assert "earliest" in warning and says in warning
        assert "17 November" not in warning


def test_vertex_has_its_own_dates_for_a_model_that_gemini_offers_too(on):
    on(2027, 2, 1)
    vertex = model_lifecycle("vertex_ai", "gemini-3.1-flash-tts-preview")
    gemini = model_lifecycle("gemini", "gemini-3.1-flash-tts-preview")
    assert vertex is not None and gemini is not None
    assert "shutdown_is_earliest" not in vertex and gemini["shutdown_is_earliest"]
    assert (
        "Google will shut gemini-3.1-flash-tts-preview down on 28 February 2027. "
        in str(lifecycle_warning(vertex))
    )
