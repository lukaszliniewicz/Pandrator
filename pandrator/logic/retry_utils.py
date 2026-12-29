"""Shared, cancellation-aware retry decisions for remote provider calls."""

from __future__ import annotations

import math
import random
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Iterator, Mapping

RETRYABLE_HTTP_STATUSES = {408, 409, 425, 429}
NON_RETRYABLE_EXCEPTION_NAMES = {
    "authenticationerror",
    "badrequesterror",
    "contentpolicyviolationerror",
    "contextwindowexceedederror",
    "defaultcredentialserror",
    "invalidrequesterror",
    "notfounderror",
    "permissiondeniederror",
    "refresherror",
    "unprocessableentityerror",
}
RETRYABLE_EXCEPTION_NAMES = {
    "apiconnectionerror",
    "apitimeouterror",
    "internalservererror",
    "ratelimiterror",
    "serviceunavailableerror",
    "timeouterror",
}
# A provider may ask which way the request should wait, never for hours.
MAX_HONOURED_RETRY_AFTER_SECONDS = 300.0
# Seconds since the epoch stay below this until the year 33658.
_RATE_LIMIT_RESET_MILLISECONDS_ABOVE = 1_000_000_000_000


def _response_from_error(error: BaseException) -> Any | None:
    current: BaseException | None = error
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        response = getattr(current, "response", None)
        if response is not None:
            return response
        next_error = getattr(current, "__cause__", None) or getattr(
            current, "__context__", None
        )
        current = next_error if isinstance(next_error, BaseException) else None
    return None


def status_code_from_error(error: BaseException) -> int:
    """Extract an HTTP status from Requests, LiteLLM, or wrapped exceptions."""
    for value in (
        getattr(error, "status_code", None),
        getattr(_response_from_error(error), "status_code", None),
    ):
        try:
            if value is not None:
                return int(value)
        except (TypeError, ValueError):
            continue
    return 0


def retryable_error(error: BaseException) -> bool:
    """Return whether repeating a provider request has a reasonable chance to work."""
    status = status_code_from_error(error)
    if status:
        return status in RETRYABLE_HTTP_STATUSES or status >= 500
    name = type(error).__name__.lower()
    if name in NON_RETRYABLE_EXCEPTION_NAMES or isinstance(
        error, (TypeError, ValueError)
    ):
        return False
    if name in RETRYABLE_EXCEPTION_NAMES:
        return True
    # Connection resets and provider SDK transport wrappers are inconsistent
    # about their exception types. An unknown status-less runtime failure gets
    # a bounded retry, while explicit validation/configuration failures do not.
    return True


def _error_chain(error: BaseException) -> Iterator[BaseException]:
    current: BaseException | None = error
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        yield current
        next_error = getattr(current, "__cause__", None) or getattr(
            current, "__context__", None
        )
        current = next_error if isinstance(next_error, BaseException) else None


def is_timeout_error(error: BaseException) -> bool:
    """Return whether an error or its cause is a timeout."""
    return any(
        isinstance(item, TimeoutError) or "timeout" in type(item).__name__.lower()
        for item in _error_chain(error)
    )


def _headers_from_error(error: BaseException) -> Mapping[str, Any]:
    headers: dict[str, Any] = {}
    for item in _error_chain(error):
        # LiteLLM leaves the synthetic response empty and keeps the provider's
        # own headers here; both places can carry rate-limit guidance.
        sources = (
            getattr(getattr(item, "response", None), "headers", None),
            getattr(item, "litellm_response_headers", None),
        )
        for source in sources:
            if not isinstance(source, Mapping):
                continue
            for key, value in source.items():
                headers.setdefault(str(key).lower(), value)
    return headers


def _retry_after_value(value: Any, *, now: datetime) -> float:
    raw = str(value or "").strip()
    if not raw:
        return 0.0
    try:
        numeric = float(raw)
        return max(0.0, numeric) if math.isfinite(numeric) else 0.0
    except (TypeError, ValueError, OverflowError):
        pass
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    delay = (
        parsed.astimezone(timezone.utc) - now.astimezone(timezone.utc)
    ).total_seconds()
    return max(0.0, delay) if math.isfinite(delay) else 0.0


def retry_after_seconds(error: BaseException, *, now: datetime | None = None) -> float:
    """Read numeric, HTTP-date, millisecond, and reset-time rate-limit headers."""
    headers = _headers_from_error(error)
    current = now or datetime.now(timezone.utc)
    delay = _retry_after_value(headers.get("retry-after"), now=current)
    try:
        milliseconds = float(headers.get("retry-after-ms") or 0)
        if math.isfinite(milliseconds):
            delay = max(delay, milliseconds / 1000.0)
    except (TypeError, ValueError, OverflowError):
        pass
    for key in ("x-ratelimit-reset", "x-rate-limit-reset"):
        try:
            reset = float(headers.get(key) or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(reset):
            continue
        if reset > _RATE_LIMIT_RESET_MILLISECONDS_ABOVE:
            # OpenRouter and some compatible gateways send milliseconds.
            delay = max(delay, reset / 1000.0 - current.timestamp())
        elif reset > 1_000_000_000:
            delay = max(delay, reset - current.timestamp())
        elif reset > 0:
            delay = max(delay, reset)
    return max(0.0, delay) if math.isfinite(delay) else 0.0


def _wait_duration_text(seconds: float) -> str:
    """A rounded-up, readable duration for the rate-limit sentence."""
    try:
        value = max(0.0, float(seconds))
    except (TypeError, ValueError):
        value = 0.0
    if not math.isfinite(value):
        value = 0.0
    minutes = max(1, math.ceil(value / 60.0))
    if minutes >= 120:
        hours = max(2, math.ceil(value / 3600.0))
        return f"{hours} hour{'s' if hours != 1 else ''}"
    return f"{minutes} minute{'s' if minutes != 1 else ''}"


def rate_limit_wait_sentence(
    wait_seconds: float,
    allowed_seconds: float,
    *,
    subject: str = "rate limit",
) -> str:
    """Say when a provider's rate limit ends and how long Pandrator will wait."""
    return (
        f"The provider's {subject} ends in about {_wait_duration_text(wait_seconds)}, "
        f"and Pandrator waits at most {_wait_duration_text(allowed_seconds)}. "
        "Continue the run after that."
    )


def _finite_nonnegative(value: Any, fallback: float = 0.0) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return fallback
    return max(0.0, result) if math.isfinite(result) else fallback


def retry_delay_seconds(
    failed_attempt: int,
    *,
    retry_after: float = 0.0,
    base_delay: float = 1.0,
    maximum_delay: float = 90.0,
    jitter_ratio: float = 0.2,
    maximum_wait: float | None = MAX_HONOURED_RETRY_AFTER_SECONDS,
) -> float:
    """Calculate capped exponential backoff while honoring provider guidance."""
    try:
        attempt = max(1, int(failed_attempt))
    except (TypeError, ValueError, OverflowError):
        attempt = 1
    ceiling = _finite_nonnegative(maximum_delay, 90.0)
    base = _finite_nonnegative(base_delay, 1.0)
    ratio = _finite_nonnegative(jitter_ratio, 0.2)
    retry_guidance = _finite_nonnegative(retry_after)
    if maximum_wait is not None:
        retry_guidance = min(
            retry_guidance,
            _finite_nonnegative(maximum_wait, MAX_HONOURED_RETRY_AFTER_SECONDS),
        )
    exponential = min(ceiling, base * (2 ** (attempt - 1)))
    jitter = exponential * ratio
    randomized = exponential + (random.uniform(-jitter, jitter) if jitter else 0.0)
    local_backoff = min(ceiling, _finite_nonnegative(randomized))
    return max(retry_guidance, local_backoff)


def wait_for_retry(
    delay: float, cancel_event: Any | None = None, pause_event: Any | None = None
) -> bool:
    """Wait for a retry; return False when cancellation or pause interrupts it."""
    seconds = max(0.0, float(delay))
    if pause_event is None:
        if cancel_event is not None and hasattr(cancel_event, "wait"):
            return not bool(cancel_event.wait(seconds))
        time.sleep(seconds)
        return True
    deadline = time.monotonic() + seconds
    while True:
        if cancel_event is not None and cancel_event.is_set():
            return False
        if pause_event.is_set():
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return True
        target = cancel_event if cancel_event is not None else pause_event
        if hasattr(target, "wait"):
            target.wait(min(0.2, remaining))
        else:
            time.sleep(min(0.2, remaining))
