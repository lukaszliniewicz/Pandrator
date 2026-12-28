"""Literal public provider discovery contracts using real requests responses."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass

import pytest
import requests

from pandrator.logic import tts_handler

BASE = "http://provider.invalid"
DEFAULT_MODEL = "tts_models/multilingual/multi-dataset/xtts_v2"
PLACEHOLDER_HEADERS = {"Authorization": "Bearer sk-placeholder"}
KEY_HEADERS = {"Authorization": "Bearer fixture-key"}
MODELS_URLS = ("http://provider.invalid/v1/models", "http://provider.invalid/models")
VOICES_URLS = (
    "http://provider.invalid/v1/audio/voices",
    "http://provider.invalid/audio/voices",
    "http://provider.invalid/v1/voices",
    "http://provider.invalid/voices",
)
FILES_URLS = ("http://provider.invalid/v1/files", "http://provider.invalid/files")
Result = requests.Response | Exception


def response(status: int = 200, payload: object = None, *, malformed: bool = False):
    result = requests.Response()
    result.status_code = status
    result.encoding = "utf-8"
    result._content = b"not JSON" if malformed else json.dumps(payload).encode("utf-8")
    return result


@dataclass(frozen=True)
class Step:
    url: str
    options: dict[str, object]
    result: Result


class GetScript:
    """A finite GET script: exact order/options, no extra or unconsumed calls."""

    def __init__(self, steps: list[Step], hook: Callable[[], None] | None = None):
        self.steps = steps
        self.index = 0
        self.hook = hook

    def get(self, url: str, **options: object) -> requests.Response:
        assert self.index < len(self.steps), f"Surplus GET: {url}"
        step = self.steps[self.index]
        assert (url, options) == (step.url, step.options)
        self.index += 1
        if self.index == 1 and self.hook:
            self.hook()
        if isinstance(step.result, Exception):
            raise step.result
        return step.result

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(tts_handler.requests, "get", self.get)

    def assert_consumed(self) -> None:
        assert self.index == len(self.steps), "Unconsumed scripted GETs"




def catalog_step(url: str, result: Result, purpose: str | None = None) -> Step:
    options: dict[str, object] = {"headers": PLACEHOLDER_HEADERS, "timeout": 8}
    if purpose is not None:
        options["params"] = {"purpose": purpose, "limit": 10000}
    return Step(url, options, result)


def failed_response(kind: int | str) -> Result:
    if kind == "malformed":
        return response(malformed=True)
    if kind == "timeout":
        return requests.exceptions.Timeout("fixture timeout")
    assert isinstance(kind, int)
    return response(kind)


@pytest.mark.parametrize("failure", (404, 405, 501, 401, 403, 500, "malformed", "timeout"))
def test_models_fallback(monkeypatch: pytest.MonkeyPatch, failure: int | str):
    script = GetScript(
        [
            catalog_step(MODELS_URLS[0], failed_response(failure)),
            catalog_step(MODELS_URLS[1], response(payload={"data": [{"id": "discovered"}]})),
        ]
    )
    script.install(monkeypatch)
    assert tts_handler.get_xtts_models(BASE) == [DEFAULT_MODEL, "discovered"]
    script.assert_consumed()


def test_models_default_preferred_exact_case_sorted_dedup(monkeypatch: pytest.MonkeyPatch):
    payload = {
        "data": [
            {"id": " zulu "},
            {"id": "beta"},
            {"id": "Beta"},
            {"id": " beta "},
            {"id": DEFAULT_MODEL},
            {"id": ""},
            "ignored",
            {},
            {"id": 7},
        ]
    }
    script = GetScript([catalog_step("http://127.0.0.1:8020/v1/models", response(payload=payload))])
    script.install(monkeypatch)
    assert tts_handler.get_xtts_models() == [DEFAULT_MODEL, "7", "Beta", "beta", "zulu"]
    script.assert_consumed()


@pytest.mark.parametrize("payload", ({"data": []}, {"unknown": ["model"]}))
def test_models_successful_empty_or_unknown_stops(monkeypatch: pytest.MonkeyPatch, payload: object):
    script = GetScript([catalog_step(MODELS_URLS[0], response(payload=payload))])
    script.install(monkeypatch)
    assert tts_handler.get_xtts_models("  http://provider.invalid///  ") == [DEFAULT_MODEL]
    script.assert_consumed()


def test_models_all_fail_and_v1_single_candidate(monkeypatch: pytest.MonkeyPatch):
    script = GetScript([catalog_step(url, response(500)) for url in MODELS_URLS])
    script.install(monkeypatch)
    assert tts_handler.get_xtts_models(BASE) == [DEFAULT_MODEL]
    script.assert_consumed()
    prefixed = GetScript([catalog_step("http://provider.invalid/v1/models", response(404))])
    prefixed.install(monkeypatch)
    assert tts_handler.get_xtts_models(" http://provider.invalid/v1/// ") == [DEFAULT_MODEL]
    prefixed.assert_consumed()


def test_speakers_default_catalog_and_file_order_purposes(monkeypatch: pytest.MonkeyPatch):
    voices = {
        "data": [{"voice_id": "zulu"}, {"id": "Alpha"}, {"id": "Alpha"}],
        "voices": [" beta ", {"name": "named"}, ""],
    }
    # Both allowed purposes apply to EACH file response, regardless of query purpose.
    user_files = {
        "data": [
            {"id": "second", "purpose": "assistants"},
            {"id": "first", "purpose": "user_data"},
            {"id": "no-purpose"},
            {"id": "ignored", "purpose": "fine-tune"},
            {"id": "Alpha", "purpose": "user_data"},
            {"id": "second"},
            "ignored",
        ]
    }
    assistant_files = {
        "data": [
            {"id": "last", "purpose": "user_data"},
            {"id": "assistant", "purpose": "assistants"},
            {"id": "first"},
            {"id": "ignored-too", "purpose": "batch"},
        ]
    }
    script = GetScript(
        [
            catalog_step("http://127.0.0.1:8020/v1/audio/voices", response(payload=voices)),
            catalog_step(
                "http://127.0.0.1:8020/v1/files", response(payload=user_files), "user_data"
            ),
            catalog_step(
                "http://127.0.0.1:8020/v1/files", response(payload=assistant_files), "assistants"
            ),
        ]
    )
    script.install(monkeypatch)
    assert tts_handler.get_xtts_speakers() == [
        "Alpha",
        "beta",
        "named",
        "zulu",
        "second",
        "first",
        "no-purpose",
        "last",
        "assistant",
    ]
    script.assert_consumed()


@pytest.mark.parametrize("failure", (404, 405, 501, 401, 500, "malformed", "timeout"))
def test_speakers_fallback_order(monkeypatch: pytest.MonkeyPatch, failure: int | str):
    script = GetScript(
        [
            *[catalog_step(url, failed_response(failure)) for url in VOICES_URLS[:3]],
            catalog_step(VOICES_URLS[3], response(payload={"voices": ["voice"]})),
            catalog_step(FILES_URLS[0], failed_response(failure), "user_data"),
            catalog_step(FILES_URLS[1], response(payload={"data": [{"id": "file"}]}), "user_data"),
            catalog_step(FILES_URLS[0], failed_response(failure), "assistants"),
            catalog_step(FILES_URLS[1], response(payload={"data": []}), "assistants"),
        ]
    )
    script.install(monkeypatch)
    assert tts_handler.get_xtts_speakers(BASE) == ["voice", "file"]
    script.assert_consumed()


def test_speakers_successful_empty_catalogs_stop_but_still_fetch_files(
    monkeypatch: pytest.MonkeyPatch,
):
    script = GetScript(
        [
            catalog_step(VOICES_URLS[0], response(payload={"data": []})),
            catalog_step(FILES_URLS[0], response(payload={"data": []}), "user_data"),
            catalog_step(FILES_URLS[0], response(payload={"data": []}), "assistants"),
        ]
    )
    script.install(monkeypatch)
    assert tts_handler.get_xtts_speakers("  http://provider.invalid///  ") == []
    script.assert_consumed()


def test_speakers_all_fail_and_v1_fewer_candidates(monkeypatch: pytest.MonkeyPatch):
    script = GetScript(
        [
            *[catalog_step(url, response(404)) for url in VOICES_URLS],
            *[
                catalog_step(url, response(500), purpose)
                for purpose in ("user_data", "assistants")
                for url in FILES_URLS
            ],
        ]
    )
    script.install(monkeypatch)
    assert tts_handler.get_xtts_speakers(BASE) == []
    script.assert_consumed()
    prefixed = GetScript(
        [
            catalog_step("http://provider.invalid/v1/audio/voices", response(404)),
            catalog_step("http://provider.invalid/v1/voices", response(404)),
            catalog_step("http://provider.invalid/v1/files", response(404), "user_data"),
            catalog_step("http://provider.invalid/v1/files", response(404), "assistants"),
        ]
    )
    prefixed.install(monkeypatch)
    assert tts_handler.get_xtts_speakers(" http://provider.invalid/v1/// ") == []
    prefixed.assert_consumed()


def test_models_parser_replaced_during_get_is_used(monkeypatch: pytest.MonkeyPatch):
    payload = {"data": [{"id": "original"}]}
    parsed: list[object] = []

    def replacement(value: object) -> list[str]:
        parsed.append(value)
        return ["late-model"]

    def replace() -> None:
        monkeypatch.setattr(tts_handler, "_extract_models_from_openai_payload", replacement)

    script = GetScript([catalog_step(MODELS_URLS[0], response(payload=payload))], hook=replace)
    script.install(monkeypatch)
    assert tts_handler.get_xtts_models(BASE) == [DEFAULT_MODEL, "late-model"]
    assert parsed == [payload]
    script.assert_consumed()


def test_speakers_file_parser_replaced_during_voice_get_is_used(
    monkeypatch: pytest.MonkeyPatch,
):
    parsed: list[tuple[object, object]] = []
    user_payload = {"data": [{"id": "user-original"}]}
    assistant_payload = {"data": [{"id": "assistant-original"}]}

    def replacement(value: object, *, allowed_purposes: object) -> list[str]:
        parsed.append((value, allowed_purposes))
        return ["late-file"]

    def replace() -> None:
        monkeypatch.setattr(tts_handler, "_extract_file_ids_from_openai_payload", replacement)

    script = GetScript(
        [
            catalog_step(VOICES_URLS[0], response(payload={"voices": ["voice"]})),
            catalog_step(FILES_URLS[0], response(payload=user_payload), "user_data"),
            catalog_step(FILES_URLS[0], response(payload=assistant_payload), "assistants"),
        ],
        hook=replace,
    )
    script.install(monkeypatch)
    assert tts_handler.get_xtts_speakers(BASE) == ["voice", "late-file"]
    assert parsed == [
        (user_payload, {"user_data", "assistants"}),
        (assistant_payload, {"user_data", "assistants"}),
    ]
    script.assert_consumed()


def test_models_default_and_merge_replaced_during_get_are_used(
    monkeypatch: pytest.MonkeyPatch,
):
    merged: list[tuple[list[str], list[str]]] = []

    def merge(preferred: list[str], discovered: list[str]) -> list[str]:
        merged.append((preferred.copy(), discovered.copy()))
        return preferred + discovered + ["merged"]

    def replace() -> None:
        monkeypatch.setattr(tts_handler, "XTTS_DEFAULT_MODEL", "late-default")
        monkeypatch.setattr(tts_handler, "_merge_catalog_with_discovered", merge)

    script = GetScript(
        [catalog_step(MODELS_URLS[0], response(payload={"data": [{"id": "model"}]}))],
        hook=replace,
    )
    script.install(monkeypatch)
    assert tts_handler.get_xtts_models(BASE) == ["late-default", "model", "merged"]
    assert merged == [(["late-default"], ["model"])]
    script.assert_consumed()


def test_speakers_late_file_policy_headers_and_dedupe_are_used(
    monkeypatch: pytest.MonkeyPatch,
):
    original_dedupe = tts_handler._dedupe_ordered
    deduped: list[list[object]] = []
    file_bases: list[str] = []

    def dedupe(items: Iterable[object]) -> list[str]:
        values = list(items)
        deduped.append(values)
        return original_dedupe(values)

    def files_urls(base: str) -> list[str]:
        file_bases.append(base)
        return ["http://provider.invalid/custom/files"]

    def replace() -> None:
        monkeypatch.setattr(tts_handler, "XTTS_DISCOVERABLE_FILE_PURPOSES", ("assistants",))
        monkeypatch.setattr(tts_handler, "_openai_files_urls", files_urls)
        monkeypatch.setattr(tts_handler, "_openai_auth_headers", lambda: KEY_HEADERS.copy())
        monkeypatch.setattr(tts_handler, "_dedupe_ordered", dedupe)

    script = GetScript(
        [
            catalog_step(VOICES_URLS[0], response(payload={"voices": ["voice"]})),
            Step(
                "http://provider.invalid/custom/files",
                {
                    "headers": KEY_HEADERS,
                    "params": {"purpose": "assistants", "limit": 10000},
                    "timeout": 8,
                },
                response(
                    payload={
                        "data": [
                            {"id": "allowed", "purpose": "assistants"},
                            {"id": "filtered", "purpose": "user_data"},
                            {"id": "no-purpose"},
                        ]
                    }
                ),
            ),
        ],
        hook=replace,
    )
    script.install(monkeypatch)
    assert tts_handler.get_xtts_speakers(BASE) == ["voice", "allowed", "no-purpose"]
    assert file_bases == [BASE]
    assert deduped == [["allowed", "no-purpose"], ["voice", "allowed", "no-purpose"]]
    script.assert_consumed()


def test_models_status_policy_replaced_during_get_is_used(monkeypatch: pytest.MonkeyPatch):
    statuses: list[int] = []

    def fallback(status: int) -> bool:
        statuses.append(status)
        return status == 200

    def replace() -> None:
        monkeypatch.setattr(tts_handler, "_should_try_next_openai_candidate", fallback)

    script = GetScript(
        [catalog_step(url, response(payload={"data": [{"id": "ignored"}]})) for url in MODELS_URLS],
        hook=replace,
    )
    script.install(monkeypatch)
    assert tts_handler.get_xtts_models(BASE) == [DEFAULT_MODEL]
    assert statuses == [200, 200]
    script.assert_consumed()


def test_models_url_policy_replaced_during_normalization_is_used(
    monkeypatch: pytest.MonkeyPatch,
):
    original_normalize = tts_handler._normalize_base_url
    normalized: list[tuple[str, str]] = []
    model_bases: list[str] = []

    def models_urls(base: str) -> list[str]:
        model_bases.append(base)
        return [f"{base}/custom/models"]

    def normalize(base: str, fallback: str) -> str:
        normalized.append((base, fallback))
        monkeypatch.setattr(tts_handler, "_openai_models_urls", models_urls)
        return original_normalize(base, fallback)

    monkeypatch.setattr(tts_handler, "_normalize_base_url", normalize)
    script = GetScript(
        [catalog_step("http://provider.invalid/custom/models", response(payload={"data": []}))]
    )
    script.install(monkeypatch)
    assert tts_handler.get_xtts_models("  http://provider.invalid///  ") == [DEFAULT_MODEL]
    assert normalized == [("  http://provider.invalid///  ", "http://127.0.0.1:8020")]
    assert model_bases == [BASE]
    script.assert_consumed()


def test_models_parser_value_error_tries_next_candidate(monkeypatch: pytest.MonkeyPatch):
    parsed: list[object] = []

    def parse(payload: object) -> list[str]:
        parsed.append(payload)
        if len(parsed) == 1:
            raise ValueError("fixture parser failure")
        return ["recovered"]

    monkeypatch.setattr(tts_handler, "_extract_models_from_openai_payload", parse)
    script = GetScript(
        [
            catalog_step(MODELS_URLS[0], response(payload={"first": True})),
            catalog_step(MODELS_URLS[1], response(payload={"second": True})),
        ]
    )
    script.install(monkeypatch)
    assert tts_handler.get_xtts_models(BASE) == [DEFAULT_MODEL, "recovered"]
    assert parsed == [{"first": True}, {"second": True}]
    script.assert_consumed()


@pytest.mark.parametrize("kind", ("models", "speakers"))
def test_xtts_catalogue_unexpected_get_error_propagates(monkeypatch: pytest.MonkeyPatch, kind: str):
    url = MODELS_URLS[0] if kind == "models" else VOICES_URLS[0]
    script = GetScript([catalog_step(url, RuntimeError("unexpected catalogue error"))])
    script.install(monkeypatch)
    with pytest.raises(RuntimeError, match="unexpected catalogue error"):
        getattr(tts_handler, f"get_xtts_{kind}")(BASE)
    script.assert_consumed()
