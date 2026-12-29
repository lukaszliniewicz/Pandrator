"""One trial speech request for a discovered custom speech service."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import urlparse

import requests
from urllib3.exceptions import HTTPError, ReadTimeoutError

from . import tts_handler
from .network_reach import AddressNotAllowed
from .tts_io_policy import redact_tts_diagnostic
from .tts_retry import TtsRetryBudgetExceeded, current_retry_budget, retry_budget_scope

TTS_DISCOVER_SAMPLE_TIMEOUT_SECONDS = 90
TTS_DISCOVER_SAMPLE_MAX_BYTES = 20 * 1024 * 1024
_DISCOVER_SAMPLE_ENDPOINT_ID = "discover-sample"
_SAMPLE_TOO_LARGE = "The service returned more than the 20 MB speech sample limit."
_SAMPLE_TIMED_OUT = "The service did not answer before the request timed out."


class SpeechSampleError(RuntimeError):
    """A trial speech request failed; the route redacts its message."""


@dataclass(frozen=True, slots=True)
class SpeechSampleResult:
    audio: bytes
    media_type: str


def _sample_settings(
    *,
    base_url: str,
    api_key: str,
    speech_path: str,
    adapter: str,
    provider: str,
    request_fields: Mapping[str, str],
    request_defaults: Mapping[str, Any],
    model: str,
    voice: str,
) -> dict[str, Any]:
    endpoint = {
        "id": _DISCOVER_SAMPLE_ENDPOINT_ID,
        "name": "Discovered speech service",
        "provider": provider,
        "api_base": base_url,
        "api_key": api_key,
        "adapter": adapter,
        "speech_path": speech_path,
        "request_fields": dict(request_fields),
        "request_defaults": dict(request_defaults),
        "default_model": model,
        "default_voice": voice,
    }
    return {
        "service": tts_handler.OPENAI_COMPAT_SERVICE,
        "openai_audio_endpoint": _DISCOVER_SAMPLE_ENDPOINT_ID,
        "xtts_model": model,
        "speaker": voice,
        "provider_configs": [endpoint],
    }


def _sniff_audio_media_type(data: bytes) -> str:
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav"
    if len(data) >= 3 and data[:3] == b"ID3":
        return "audio/mpeg"
    if len(data) >= 4 and data[:4] == b"OggS":
        return "audio/ogg"
    if len(data) >= 4 and data[:4] == b"fLaC":
        return "audio/flac"
    if len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0:
        version_bits = (data[1] >> 3) & 0x03
        layer_bits = (data[1] >> 1) & 0x03
        if version_bits != 0b01 and layer_bits != 0b00:
            return "audio/mpeg"
    return ""


def _origin(url: str) -> tuple[str, str | None, int | None]:
    parsed = urlparse(url)
    return (
        parsed.scheme,
        parsed.hostname,
        parsed.port or {"http": 80, "https": 443}.get(parsed.scheme),
    )


def _validate_sample_url(base_url: str, speech_path: str) -> str:
    sample_url = tts_handler._configured_endpoint_url(base_url, speech_path)
    if _origin(sample_url) != _origin(str(base_url or "").strip()):
        raise SpeechSampleError(
            f"The speech address {sample_url} leads to another server than "
            f"{base_url}, so nothing was sent to it."
        )
    return sample_url


def _audio_response_error_detail(body: bytes, content_type: str, api_key: str = "") -> str:
    text = body.decode("utf-8", errors="replace")
    detail: Any = ""
    if "json" in content_type.lower() or text.lstrip().startswith(("{", "[")):
        try:
            payload = json.loads(text)
        except (ValueError, json.JSONDecodeError):
            payload = None
        if isinstance(payload, dict):
            provider_error = payload.get("error")
            if isinstance(provider_error, dict):
                detail = provider_error.get("message")
            elif isinstance(provider_error, str):
                detail = provider_error
            if not isinstance(detail, str) or not detail.strip():
                detail = payload.get("detail") or payload.get("message")
    if not isinstance(detail, str) or not detail.strip():
        detail = text if not text.lstrip().startswith(("<", "{", "[")) else ""
    if not isinstance(detail, str):
        detail = ""
    safe_detail = " ".join(redact_tts_diagnostic(detail).split())
    if api_key:
        safe_detail = safe_detail.replace(api_key, "[REDACTED]")
    return safe_detail[:1000]


def _limit_next_read(response: requests.Response, seconds: float) -> None:
    try:
        response.raw._fp.fp.raw._sock.settimeout(seconds)
    except (AttributeError, OSError):
        pass  # Without its socket, the timeout of the request itself holds.


def _read_bounded_response(response: requests.Response) -> bytes:
    limit = TTS_DISCOVER_SAMPLE_MAX_BYTES
    content_length = str(response.headers.get("Content-Length") or "").strip()
    if content_length.isdigit() and int(content_length) > limit:
        raise SpeechSampleError(_SAMPLE_TOO_LARGE)
    if response.raw is None:
        content = response.content or b""
        if len(content) > limit:
            raise SpeechSampleError(_SAMPLE_TOO_LARGE)
        return content
    budget = current_retry_budget()
    chunks: list[bytes] = []
    total = 0
    while True:
        if budget is not None:
            remaining = budget.remaining_seconds(start=True)
            if remaining <= 0:
                raise SpeechSampleError(_SAMPLE_TIMED_OUT)
            _limit_next_read(response, remaining)
        try:
            # One packet at a time, so that a server which sends its answer byte by
            # byte cannot outlive the deadline either.
            chunk = response.raw.read1(64 * 1024, decode_content=True)
        except ReadTimeoutError as error:
            raise SpeechSampleError(_SAMPLE_TIMED_OUT) from error
        except HTTPError as error:
            raise SpeechSampleError(
                f"Could not read the service's answer: {error}"
            ) from error
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise SpeechSampleError(_SAMPLE_TOO_LARGE)
        chunks.append(chunk)
    return b"".join(chunks)


def request_speech_sample(
    *,
    base_url: str,
    api_key: str,
    speech_path: str,
    adapter: str,
    provider: str,
    request_fields: Mapping[str, str],
    request_defaults: Mapping[str, Any],
    model: str,
    voice: str,
    text: str,
) -> SpeechSampleResult:
    _validate_sample_url(base_url, speech_path)
    settings = _sample_settings(
        base_url=base_url,
        api_key=api_key,
        speech_path=speech_path,
        adapter=adapter,
        provider=provider,
        request_fields=request_fields,
        request_defaults=request_defaults,
        model=model,
        voice=voice,
    )
    timeout = TTS_DISCOVER_SAMPLE_TIMEOUT_SECONDS
    response = None
    try:
        with retry_budget_scope(timeout):
            response = tts_handler._request_openai_compatible_audio(
                text,
                settings,
                single_request=True,
                stream=True,
            )
            status = int(response.status_code)
            content_type = str(response.headers.get("Content-Type") or "")
            body = _read_bounded_response(response)
    except (TtsRetryBudgetExceeded, requests.exceptions.Timeout) as error:
        raise SpeechSampleError(_SAMPLE_TIMED_OUT) from error
    except requests.exceptions.RequestException as error:
        raise SpeechSampleError(f"Could not reach the service: {error}") from error
    except (SpeechSampleError, AddressNotAllowed):
        raise
    except Exception as error:
        raise SpeechSampleError(
            str(error) or "The service could not produce a sample."
        ) from error
    finally:
        if response is not None:
            response.close()
    if status != 200:
        detail = _audio_response_error_detail(body, content_type, api_key)
        if detail:
            raise SpeechSampleError(f"The service answered {status}: {detail}")
        raise SpeechSampleError(f"The service answered {status}.")
    media_type = _sniff_audio_media_type(body)
    if not media_type:
        detail = _audio_response_error_detail(body, content_type, api_key)
        if detail:
            raise SpeechSampleError(f"The service answered 200: {detail}")
        raise SpeechSampleError(
            "The service answered 200, but did not return speech audio."
        )
    return SpeechSampleResult(audio=body, media_type=media_type)
