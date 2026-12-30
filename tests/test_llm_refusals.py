"""Language model refusals stop at once with their reason and no key."""

from __future__ import annotations

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from pandrator.logic import llm_handler, retry_utils
from pandrator.logic.dubbing import llm_config, llm_correction, llm_translation
from pandrator.logic.source_cleaning.agent import (
    SourceCleaningAgentConfig,
    SourceCleaningModelError,
    run_source_cleaning_agent,
)
from pandrator.logic.source_cleaning.pdf_text_adapter import build_source_document_from_text

SECRET_KEY = "sk-synthetic-secret-key-1234567890"


class _LLMServer:
    """A local OpenAI-compatible server with scripted answers."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.requests: list[dict] = []
        self.connections = 0
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *_args):
                pass

            def do_POST(self):
                owner.connections += 1
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                try:
                    payload = json.loads(body.decode("utf-8"))
                except (UnicodeError, json.JSONDecodeError):
                    payload = {}
                owner.requests.append(
                    {"path": self.path, "headers": dict(self.headers), "body": payload}
                )
                answer = (
                    owner.answers.pop(0)
                    if owner.answers
                    else (
                        500,
                        {"Content-Type": "application/json"},
                        json.dumps({"error": {"message": "no synthetic answer left"}}).encode(),
                    )
                )
                if callable(answer):
                    answer = answer()
                status, headers, payload_bytes = answer
                self.send_response(status)
                for key, value in headers.items():
                    if key.lower() != "content-length":
                        self.send_header(key, value)
                self.send_header("Content-Length", str(len(payload_bytes)))
                self.end_headers()
                self.wfile.write(payload_bytes)
                self.wfile.flush()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_args):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=30)

    @property
    def api_base(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"


def _json(status: int, payload: dict, headers: dict | None = None):
    return (
        status,
        {"Content-Type": "application/json", **(headers or {})},
        json.dumps(payload).encode(),
    )


def _success(content: str = "OK"):
    return _json(
        200,
        {
            "id": "chatcmpl-fixture",
            "object": "chat.completion",
            "created": 1,
            "model": "m",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        },
    )


def _error(status: int, message: str, headers: dict | None = None):
    return _json(
        status,
        {"error": {"message": message, "type": "fixture_error"}},
        headers,
    )


def _provider(api_base: str, api_key: str = SECRET_KEY) -> dict:
    return {
        "id": "lm",
        "name": "lm",
        "provider": "openai",
        "api_base": api_base,
        "api_key": api_key,
        "is_custom": True,
        "models": ["m"],
    }


def _llm_settings(api_base: str, **overrides) -> dict:
    return {
        "request_timeout_seconds": 5,
        "llm_max_attempts": 2,
        "provider_configs": [_provider(api_base)],
        **overrides,
    }


def _complete(api_base: str, **overrides):
    settings = _llm_settings(api_base, **overrides)
    return llm_handler.chat_completion_with_metadata(
        messages=[{"role": "user", "content": "Say OK."}],
        model_name="custom:lm/m",
        llm_settings=settings,
    )


def test_401_is_named_at_once_and_the_key_is_redacted():
    with _LLMServer([_error(401, f"Incorrect API key provided: {SECRET_KEY}")]) as server:
        waited = Mock()
        with patch.object(llm_handler, "wait_for_retry", waited):
            with pytest.raises(llm_handler.LLMRequestError) as raised:
                _complete(server.api_base, llm_max_attempts=5)
    assert len(server.requests) == 1
    waited.assert_not_called()
    assert raised.value.status_code == 401
    assert "Incorrect API key provided" in str(raised.value)
    assert SECRET_KEY not in str(raised.value)
    assert "[REDACTED]" in str(raised.value)


def test_404_is_named_at_once():
    with _LLMServer([_error(404, "The model `m` does not exist")]) as server:
        waited = Mock()
        with patch.object(llm_handler, "wait_for_retry", waited):
            with pytest.raises(llm_handler.LLMRequestError) as raised:
                _complete(server.api_base, llm_max_attempts=5)
    assert len(server.requests) == 1
    waited.assert_not_called()
    assert raised.value.status_code == 404
    assert "does not exist" in str(raised.value)


def test_429_with_retry_after_is_waited_out():
    with _LLMServer(
        [
            _error(429, "slow down", {"Retry-After": "3"}),
            _success(),
        ]
    ) as server:
        delays: list[float] = []
        with patch.object(
            llm_handler,
            "wait_for_retry",
            side_effect=lambda delay, cancel_event=None: delays.append(delay) or True,
        ):
            result = _complete(server.api_base, llm_max_attempts=3)
    assert result.content == "OK"
    assert len(server.requests) == 2
    assert len(delays) == 1 and delays[0] >= 3.0


def test_429_without_retry_after_uses_backoff_and_recovers():
    with _LLMServer([_error(429, "slow down"), _success()]) as server:
        delays: list[float] = []
        with patch.object(
            llm_handler,
            "wait_for_retry",
            side_effect=lambda delay, cancel_event=None: delays.append(delay) or True,
        ):
            result = _complete(server.api_base, llm_max_attempts=3)
    assert result.content == "OK"
    assert len(server.requests) == 2
    assert len(delays) == 1 and 0.0 < delays[0] < 3.0


def test_429_with_a_rate_limit_beyond_the_cap_stops_with_its_end():
    reset_ms = int((time.time() + 7200) * 1000)
    with _LLMServer(
        [
            _error(
                429,
                "rate limited",
                {"X-RateLimit-Reset": str(reset_ms)},
            )
        ]
    ) as server:
        waited = Mock()
        with patch.object(llm_handler, "wait_for_retry", waited):
            with pytest.raises(llm_handler.LLMRequestError) as raised:
                _complete(server.api_base, llm_max_attempts=3)
    assert len(server.requests) == 1
    waited.assert_not_called()
    message = str(raised.value)
    assert message == (
        "The provider's rate limit ends in about 2 hours, and Pandrator waits "
        "at most 5 minutes. Continue the run after that."
    )
    assert raised.value.status_code == 429


def test_500_is_retried_within_the_attempt_limit_and_keeps_its_reason():
    with _LLMServer([_error(500, "upstream is unwell"), _error(500, "still unwell")]) as server:
        delays: list[float] = []
        with patch.object(
            llm_handler,
            "wait_for_retry",
            side_effect=lambda delay, cancel_event=None: delays.append(delay) or True,
        ):
            with pytest.raises(llm_handler.LLMRequestError) as raised:
                _complete(server.api_base, llm_max_attempts=2)
    assert len(server.requests) == 2
    assert len(delays) == 1
    assert raised.value.status_code == 500
    assert "still unwell" in str(raised.value)


def test_a_server_that_never_answers_gets_one_repeat_then_stops():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(20)
    accepted: list[socket.socket] = []
    stop = threading.Event()

    def accept_forever():
        while not stop.is_set():
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            accepted.append(connection)

    thread = threading.Thread(target=accept_forever, daemon=True)
    thread.start()
    api_base = f"http://127.0.0.1:{listener.getsockname()[1]}/v1"
    delays: list[float] = []
    started = time.monotonic()
    try:
        with patch.object(
            llm_handler,
            "wait_for_retry",
            side_effect=lambda delay, cancel_event=None: delays.append(delay) or True,
        ):
            with pytest.raises(llm_handler.LLMRequestError):
                _complete(
                    api_base,
                    request_timeout_seconds=1,
                    llm_max_attempts=5,
                )
        elapsed = time.monotonic() - started
    finally:
        stop.set()
        listener.close()
        for connection in accepted:
            connection.close()
        thread.join(timeout=2)
    assert len(accepted) == 2
    assert len(delays) == 1
    assert elapsed < 30


def _srt() -> str:
    return "1\n00:00:00,000 --> 00:00:01,000\nHello.\n\n2\n00:00:01,000 --> 00:00:02,000\nBye.\n"


def test_translation_stops_with_the_provider_reason_in_one_call():
    with _LLMServer([_error(401, f"bad key {SECRET_KEY}")]) as server:
        settings = {
            "translation_backend": "llm",
            "translation_model": "custom:lm/m",
            "original_language": "English",
            "target_language": "pl",
            "llm_provider_configs": [_provider(server.api_base)],
            "request_timeout_seconds": 5,
            "char_limit": 6000,
            "max_segments_per_batch": 40,
            "context": True,
            "glossary_enabled": False,
        }
        with pytest.raises(llm_handler.LLMRequestError) as raised:
            llm_translation.translate_srt_content(_srt(), settings)
    assert len(server.requests) == 1
    assert "bad key" in str(raised.value)
    assert SECRET_KEY not in str(raised.value)


def test_correction_stops_with_the_provider_reason_in_one_call():
    with _LLMServer([_error(401, f"bad key {SECRET_KEY}")]) as server:
        settings = {
            "correction_model": "custom:lm/m",
            "original_language": "English",
            "llm_provider_configs": [_provider(server.api_base)],
            "request_timeout_seconds": 5,
            "char_limit": 6000,
            "max_segments_per_batch": 40,
            "context": True,
        }
        with pytest.raises(llm_handler.LLMRequestError) as raised:
            llm_correction.correct_srt_content(_srt(), settings)
    assert len(server.requests) == 1
    assert "bad key" in str(raised.value)
    assert SECRET_KEY not in str(raised.value)


def test_source_cleaning_stops_with_the_provider_reason_in_one_call():
    with _LLMServer([_error(401, f"bad key {SECRET_KEY}")]) as server:
        document = build_source_document_from_text("One line.\nAnother line.")
        with pytest.raises(SourceCleaningModelError) as raised:
            run_source_cleaning_agent(
                document,
                llm_settings=_llm_settings(server.api_base),
                config=SourceCleaningAgentConfig(
                    model_name="custom:lm/m",
                    phase_name="navigation",
                    max_iterations=3,
                ),
            )
    assert len(server.requests) == 1
    assert "bad key" in str(raised.value)
    assert SECRET_KEY not in str(raised.value)


def test_configured_timeout_below_600_counts_and_sdk_retries_are_off():
    resolved = llm_config.resolve_dubbing_llm_settings(
        {
            "correction_model": "custom:lm/m",
            "request_timeout_seconds": 5,
            "llm_provider_configs": [_provider("http://127.0.0.1:9/v1")],
        },
        stage="correction",
    )
    assert resolved.llm_settings["request_timeout_seconds"] == 5
    defaulted = llm_config.resolve_dubbing_llm_settings(
        {
            "correction_model": "custom:lm/m",
            "llm_provider_configs": [_provider("http://127.0.0.1:9/v1")],
        },
        stage="correction",
    )
    assert defaulted.llm_settings["request_timeout_seconds"] == 600


def test_request_payload_sends_small_timeout_and_no_sdk_retries():
    captured: dict = {}

    def completion(**kwargs):
        captured.update(kwargs)
        return {"choices": [{"message": {"content": "OK"}}]}

    with patch(
        "pandrator.logic.llm_handler._get_litellm_clients",
        return_value=(completion, None),
    ):
        result = llm_handler.chat_completion_with_metadata(
            messages=[{"role": "user", "content": "hi"}],
            model_name="openai/gpt-5.4-mini",
            llm_settings={"request_timeout_seconds": 2, "provider_configs": []},
        )
    assert result.content == "OK"
    assert captured["timeout"] == 2
    assert captured["max_retries"] == 0


def test_retry_after_is_read_from_litellm_response_headers():
    class RateLimited(RuntimeError):
        status_code = 429
        response = SimpleNamespace(headers={})
        litellm_response_headers = {"retry-after": "37"}

    delay = retry_utils.retry_after_seconds(RateLimited("slow down"))
    assert delay == pytest.approx(37.0)


def test_anthropic_model_refresh_asks_for_full_pages_and_follows_the_cursor():
    responses = []

    def page(payload):
        response = Mock(status_code=200, headers={"content-type": "application/json"})
        response.json.return_value = payload
        responses.append(response)
        return response

    http_client = Mock()
    http_client.get.side_effect = [
        page({"data": [{"id": "claude-a"}], "has_more": True, "last_id": "claude-a"}),
        page({"data": [{"id": "claude-b"}], "has_more": False}),
    ]
    with (
        patch.object(
            llm_handler,
            "_litellm_module",
            SimpleNamespace(module_level_client=http_client),
        ),
        patch(
            "pandrator.logic.llm_handler._get_litellm_clients",
            return_value=(object(), Mock()),
        ),
    ):
        result = llm_handler.discover_provider_models(
            {
                "provider": "anthropic",
                "api_base": "https://api.anthropic.com/v1",
                "api_key": "secret",
                "models": [],
            }
        )
    assert result.models == ("claude-a", "claude-b")
    first = http_client.get.call_args_list[0].kwargs["url"]
    second = http_client.get.call_args_list[1].kwargs["url"]
    assert first == "https://api.anthropic.com/v1/models?limit=1000"
    assert second == ("https://api.anthropic.com/v1/models?limit=1000&after_id=claude-a")


def test_gemini_model_refresh_asks_for_full_pages_and_follows_the_token():
    def page(payload):
        response = Mock(status_code=200, headers={"content-type": "application/json"})
        response.json.return_value = payload
        return response

    http_client = Mock()
    http_client.get.side_effect = [
        page({"models": [{"name": "models/gemini-a"}], "nextPageToken": "next-token"}),
        page({"models": [{"name": "models/gemini-b"}]}),
    ]
    with (
        patch.object(
            llm_handler,
            "_litellm_module",
            SimpleNamespace(module_level_client=http_client),
        ),
        patch(
            "pandrator.logic.llm_handler._get_litellm_clients",
            return_value=(object(), Mock()),
        ),
    ):
        result = llm_handler.discover_provider_models(
            {
                "provider": "gemini",
                "api_base": "https://generativelanguage.googleapis.com/v1beta",
                "api_key": "secret",
                "models": [],
            }
        )
    assert "gemini-a" in result.models and "gemini-b" in result.models
    first = http_client.get.call_args_list[0].kwargs["url"]
    second = http_client.get.call_args_list[1].kwargs["url"]
    assert first.endswith("/models?pageSize=1000")
    assert second.endswith("/models?pageSize=1000&pageToken=next-token")
