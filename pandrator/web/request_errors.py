"""Safe messages for refused requests and logging for unexpected missing keys."""

from __future__ import annotations

import traceback
from collections.abc import Callable
from threading import Lock
from typing import Any

from flask import current_app, has_request_context
from pydantic import ValidationError

from .access.not_found import NotFound

_MAX_PARTS = 3
_PREFIXES = ("String ", "Input ")
_VALUE_ERROR_PREFIX = "Value error, "

IMPOSSIBLE_RESPONSE_MESSAGE = (
    "Something went wrong. Reload the page; details are in Activity & logs."
)

_reported_key_error_places: set[tuple[str, int]] = set()
_reported_key_error_lock = Lock()


def validation_error_message(error: ValidationError) -> str:
    """Name up to three invalid fields and their reasons, never their values."""
    parts: list[str] = []
    for item in error.errors(include_input=False, include_context=False):
        loc = item.get("loc") or ()
        place = ".".join(
            str(part + 1) if isinstance(part, int) else str(part)
            for part in loc
        )
        reason = str(item.get("msg") or "Invalid value.").strip()
        if reason.startswith(_VALUE_ERROR_PREFIX):
            reason = reason[len(_VALUE_ERROR_PREFIX):].strip()
        else:
            for prefix in _PREFIXES:
                if reason.startswith(prefix):
                    reason = reason[len(prefix):].strip()
                    break
        parts.append(f"{place}: {reason}" if place else reason)
        if len(parts) >= _MAX_PARTS:
            break
    return "; ".join(parts) or "The request payload is invalid."


def error_message(error: Exception) -> str:
    """Report a ValidationError by field and reason, otherwise its own text."""
    if isinstance(error, ValidationError):
        return validation_error_message(error)
    return str(error)


def not_found_response(
    error: KeyError,
    message: str,
    respond: Callable[..., Any],
) -> Any:
    """Answer the same 404 as before, logging a plain KeyError as a fault."""
    _log_plain_key_error(error)
    return respond("not_found", message, 404)


def _log_plain_key_error(error: KeyError) -> None:
    """Log one raise place per server run for a plain KeyError in a mapper."""
    if isinstance(error, NotFound):
        return
    frames = traceback.extract_tb(error.__traceback__)
    frame = frames[-1] if frames else None
    place = (frame.filename, frame.lineno or 0) if frame else ("unknown", 0)
    with _reported_key_error_lock:
        if place in _reported_key_error_places:
            return
        _reported_key_error_places.add(place)
    if not has_request_context():
        return
    services = current_app.extensions.get("pandrator")
    redactor = (
        services.get("redactor")
        if isinstance(services, dict)
        else getattr(services, "redactor", None)
    )
    current_app.logger.error(
        "Unexpected KeyError at %s:%s while answering 404 (a row may be missing): %s",
        place[0],
        place[1],
        getattr(redactor, "redact", str)(error),
        exc_info=(type(error), error, error.__traceback__),
    )


__all__ = [
    "IMPOSSIBLE_RESPONSE_MESSAGE",
    "error_message",
    "not_found_response",
    "validation_error_message",
]
