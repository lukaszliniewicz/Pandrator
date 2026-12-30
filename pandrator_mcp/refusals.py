"""What of a refusal from Pandrator or its Manager may reach the assistant.

Both answer a refused request with an envelope of code, message and details,
and take secrets out of it themselves. The assistant gets all three, cut to a
sensible length and without addresses that only mean something inside the
host's network.
"""

from __future__ import annotations

import ipaddress
import re
from typing import Any

# Application 409 codes whose message can carry host paths, operating-system
# errors or database text. The code is reported; the message stays on the host.
OPAQUE_CONFLICT_CODES = frozenset(
    {
        "artifact_delete_failed",
        "checkpoint_missing",
        "folder_conflict",
        "fork_failed",
        "invalid_request",
        "unsafe_storage",
    }
)

_MESSAGE_LIMIT = 2_000
_SECRET_KEY_ENDINGS = (
    "api_key",
    "authorization",
    "credential",
    "password",
    "secret",
    "token",
)
# Parts of a field error that repeat what was sent, or link to a library.
_ECHOED_FIELD_ERROR_KEYS = frozenset({"ctx", "input", "url"})
_URL = re.compile(r"\b(?:https?|wss?)://(\[[^\]\s]*\]|[^\s/:?#\"'<>]+)(?::\d+)?")
_IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?(?![\w.]*\d)")
_INTERNAL_SUFFIXES = (".internal", ".lan", ".local", ".localhost", ".home.arpa")
_HIDDEN = "[internal address]"


def _is_internal_host(host: str) -> bool:
    name = host.strip("[]").rstrip(".").casefold()
    try:
        return not ipaddress.ip_address(name).is_global
    except ValueError:
        return "." not in name or name.endswith(_INTERNAL_SUFFIXES)


def safe_text(value: str, limit: int = _MESSAGE_LIMIT) -> str:
    text = _URL.sub(
        lambda found: _HIDDEN if _is_internal_host(found[1]) else found[0], value
    )
    text = _IPV4.sub(
        lambda found: _HIDDEN
        if _is_internal_host(found[0].split(":")[0])
        else found[0],
        text,
    )
    return text[:limit]


def _safe_value(value: Any, depth: int) -> Any:
    if isinstance(value, str):
        return safe_text(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if depth >= 5:
        return None
    if isinstance(value, dict):
        return {
            str(key)[:120]: _safe_value(item, depth + 1)
            for key, item in list(value.items())[:50]
            if not str(key).casefold().endswith(_SECRET_KEY_ENDINGS)
        }
    if isinstance(value, list):
        return [_safe_value(item, depth + 1) for item in value[:100]]
    return None


def safe_details(value: Any) -> dict[str, Any]:
    """The details of an envelope; a list of field errors goes under ``errors``."""

    if isinstance(value, list):
        return {
            "errors": [
                _safe_value(
                    {
                        key: item
                        for key, item in entry.items()
                        if key not in _ECHOED_FIELD_ERROR_KEYS
                    }
                    if isinstance(entry, dict)
                    else entry,
                    1,
                )
                for entry in value[:20]
            ]
        }
    if not isinstance(value, dict):
        return {}
    return _safe_value(dict(list(value.items())[:20]), 0)


def envelope(payload: Any) -> tuple[str, str, Any]:
    """Code, message and details of a refusal; empty where the body has none."""

    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return "", "", None
    return (
        str(error.get("code") or "").strip()[:160],
        safe_text(str(error.get("message") or "").strip()),
        error.get("details"),
    )
