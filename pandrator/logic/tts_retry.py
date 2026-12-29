"""Elapsed budgets and shared quota admission for TTS synthesis retries."""

from __future__ import annotations

import contextvars
import hashlib
import json
import math
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterator

from .retry_utils import is_timeout_error, status_code_from_error


class TtsConfigurationError(ValueError):
    """A speech setting cannot work; repeating the request will not help."""


class TtsNoAudioError(RuntimeError):
    """A completed provider response that carries no audio.

    ``refusal_reason`` is set when the provider said why, for example a safety
    block; such a request will not succeed when repeated unchanged.
    """

    def __init__(self, message: str, *, refusal_reason: str = ""):
        super().__init__(message)
        self.refusal_reason = refusal_reason

DEFAULT_TTS_MAX_ATTEMPTS = 10
DEFAULT_TTS_RETRY_TIMEOUT_SECONDS = 900
# An empty audio response without a stated reason is retried this many times
# at most: repeating it usually means the provider declined the text.
NO_AUDIO_MAX_ATTEMPTS = 3
# A service that does not answer gets a few quick tries, not the full budget.
UNREACHABLE_MAX_ATTEMPTS = 3
# The shared gate never stays closed longer than the longest retry budget.
MAX_SHARED_COOLDOWN_SECONDS = 3600.0

# What audio.cpp says, as HTTP 500, about failures that call for different
# handling. Every other answer gets the ordinary attempts.
#
# The request itself is at fault: repeating it gives the same answer.
AUDIO_CPP_UNCHANGING_ERRORS = (
    r"unsupported .+ language tag:",
    r"unknown .+ request option:",
    r"audiovae encoder sample capacity exceeded",
    r"requires speaker reference audio, not a cached voice id",
    r"\brequires reference_text\b",
    r"no entry for codepoint",
)
# The graphics card is full: worth one more try after unloading the models.
AUDIO_CPP_MEMORY_ERRORS = (
    r"failed to allocate",
    r"buffer allocation failed",
    r"out of memory",
    r"allocateMemory",
)
# The model lost its way; another attempt draws another seed and may not.
AUDIO_CPP_DRAW_ERRORS = (
    r"reached max_tokens",
    r"before an audio end token",
)
AUDIO_CPP_DRAW_ATTEMPTS = 3
AUDIO_CPP_DRAW_RETRY_SECONDS = 1.0
# A server that answers is running, so there is no point in waiting long.
AUDIO_CPP_MAX_RETRY_DELAY_SECONDS = 10.0


def classify_audio_cpp_error(detail: str) -> str:
    """Return "unchanging", "memory", "draw" or "" for an audio.cpp message."""
    for kind, patterns in (
        ("unchanging", AUDIO_CPP_UNCHANGING_ERRORS),
        ("memory", AUDIO_CPP_MEMORY_ERRORS),
        ("draw", AUDIO_CPP_DRAW_ERRORS),
    ):
        if any(re.search(pattern, detail, re.IGNORECASE) for pattern in patterns):
            return kind
    return ""


TTS_FAILURE_LABELS = {
    "content_refused": "the provider declined the text",
    "no_audio": "no audio returned",
    "rate_limited": "rate limited",
    "provider_unavailable": "provider unavailable",
    "timeout": "timed out",
    "unreachable": "the service is not answering",
    "provider_error": "provider error",
}
# A run skips a segment that failed for one of these reasons instead of failing.
SKIPPABLE_TTS_FAILURES = frozenset({"content_refused", "no_audio"})


def _error_chain(error: BaseException) -> Iterator[BaseException]:
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__


_UNREACHABLE_ERROR_NAMES = frozenset({
    "connectionerror",
    "connectionrefusederror",
    "maxretryerror",
    "nameresolutionerror",
    "newconnectionerror",
})
_UNREACHABLE_TEXT = re.compile(
    r"Failed to establish a new connection|Connection refused|actively refused"
    r"|NameResolutionError|Failed to resolve|getaddrinfo failed"
    r"|Name or service not known|Temporary failure in name resolution"
    r"|Network is unreachable|No route to host",
    re.IGNORECASE,
)


def _service_not_answering(error: BaseException) -> bool:
    for item in _error_chain(error):
        if type(item).__name__.lower() in _UNREACHABLE_ERROR_NAMES:
            return True
        if isinstance(item, ConnectionError) or _UNREACHABLE_TEXT.search(str(item)):
            return True
    return False


def tts_failure_reason(error: BaseException | None) -> str:
    """Classify a provider failure for progress messages and run results.

    A reason recorded where the failure was classified wins. Otherwise a rate
    limit, outage or timeout on the final error comes before an earlier empty
    response in its chain, so an exhausted retry budget is never mistaken for
    a refusal.
    """
    if error is None:
        return "provider_error"
    for item in _error_chain(error):
        reason = getattr(item, "reason", None)
        if isinstance(reason, str) and reason in TTS_FAILURE_LABELS:
            return reason
    status = status_code_from_error(error)
    if status == 429:
        return "rate_limited"
    if status in {502, 503, 504}:
        return "provider_unavailable"
    if status == 408 or is_timeout_error(error):
        return "timeout"
    if _service_not_answering(error):
        return "unreachable"
    for item in _error_chain(error):
        if isinstance(item, TtsNoAudioError):
            return "content_refused" if item.refusal_reason else "no_audio"
    return "provider_error"


def retry_reason_suffix(reason: str) -> str:
    """A short cause for a retry progress message, such as ": rate limited"."""
    label = TTS_FAILURE_LABELS.get(reason)
    return f": {label}" if label else ""


def normalize_retry_timeout_seconds(value: Any) -> int:
    """Normalize the persisted retry budget to its supported integer range."""
    try:
        timeout = int(value)
    except (TypeError, ValueError, OverflowError):
        timeout = DEFAULT_TTS_RETRY_TIMEOUT_SECONDS
    return max(1, min(3600, timeout))


class TtsRetryPaused(RuntimeError):
    """A pause ended the wait between two attempts."""


class TtsRetryBudgetExceeded(TimeoutError):
    """A retry operation has no elapsed budget left for another action."""

    def __init__(self, message: str, *, status_code: int = 0):
        super().__init__(message)
        self.status_code = int(status_code or 0)


class TtsRetryBudget:
    """A lazy monotonic deadline shared by one logical synthesis operation."""

    def __init__(
        self,
        maximum_elapsed_seconds: int | float = DEFAULT_TTS_RETRY_TIMEOUT_SECONDS,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.maximum_elapsed_seconds = normalize_retry_timeout_seconds(
            maximum_elapsed_seconds
        )
        self._clock = clock
        self._started_at: float | None = None

    def start(self) -> None:
        if self._started_at is None:
            self._started_at = self._clock()

    @property
    def started(self) -> bool:
        return self._started_at is not None

    def remaining_seconds(self, *, start: bool = False) -> float:
        if self._started_at is None:
            if not start:
                return float(self.maximum_elapsed_seconds)
            self.start()
        assert self._started_at is not None
        return max(
            0.0,
            float(self.maximum_elapsed_seconds) - (self._clock() - self._started_at),
        )

    def ensure_time_remaining(self, action: str = "continue synthesis") -> float:
        remaining = self.remaining_seconds(start=True)
        if remaining <= 0:
            raise TtsRetryBudgetExceeded(
                f"The TTS retry budget expired before it could {action}."
            )
        return remaining

    def request_timeout(self, default_seconds: float) -> float:
        try:
            default = float(default_seconds)
        except (TypeError, ValueError, OverflowError):
            default = float(DEFAULT_TTS_RETRY_TIMEOUT_SECONDS)
        if not math.isfinite(default) or default <= 0:
            default = float(DEFAULT_TTS_RETRY_TIMEOUT_SECONDS)
        remaining = self.ensure_time_remaining("start a provider request")
        return min(default, remaining)


_active_budget: contextvars.ContextVar[TtsRetryBudget | None] = contextvars.ContextVar(
    "pandrator_tts_retry_budget", default=None
)


def current_retry_budget() -> TtsRetryBudget | None:
    return _active_budget.get()


@contextmanager
def retry_budget_scope(
    timeout_seconds: int | float = DEFAULT_TTS_RETRY_TIMEOUT_SECONDS,
    *,
    clock: Callable[[], float] = time.monotonic,
) -> Iterator[TtsRetryBudget]:
    """Install one lazy budget, reusing it through recursive wrappers."""
    active = current_retry_budget()
    if active is not None:
        yield active
        return
    budget = TtsRetryBudget(timeout_seconds, clock=clock)
    token = _active_budget.set(budget)
    try:
        yield budget
    finally:
        _active_budget.reset(token)


def request_timeout(default_seconds: float) -> float:
    """Clamp a provider timeout to this synthesis operation's remaining time."""
    budget = current_retry_budget()
    return (
        default_seconds
        if budget is None
        else budget.request_timeout(default_seconds)
    )


def make_retry_scope_key(
    *,
    provider: str,
    endpoint: str,
    model: str,
    account: str = "",
    project: str = "",
    location: str = "",
) -> str:
    """Return an opaque key; credentials and endpoint details are never retained."""
    account_digest = (
        hashlib.sha256(account.encode("utf-8", "surrogatepass")).hexdigest()
        if account
        else ""
    )
    scope = {
        "provider": str(provider or "").strip().lower(),
        "endpoint": str(endpoint or "").strip().rstrip("/").lower(),
        "model": str(model or "").strip().lower(),
        "account": account_digest,
        "project": str(project or "").strip().lower(),
        "location": str(location or "").strip().lower(),
    }
    payload = json.dumps(scope, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8", "surrogatepass")).hexdigest()


@dataclass(frozen=True, slots=True)
class TtsRetryAdmission:
    scope_key: str
    generation: int


@dataclass(slots=True)
class _GateState:
    blocked_until: float = 0.0
    generation: int = 0
    recovering: bool = False
    next_admission: float = 0.0


class TtsRetryGate:
    """Process-local shared 429 cooldown with staggered recovery admissions."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        waiter: Callable[..., bool] | None = None,
    ) -> None:
        self._clock = clock
        self._waiter = waiter or self._default_waiter
        self._lock = threading.Lock()
        self._states: dict[str, _GateState] = {}

    @staticmethod
    def _default_waiter(
        delay: float, cancel_event: Any | None, pause_event: Any | None = None
    ) -> bool:
        from . import retry_utils

        return retry_utils.wait_for_retry(delay, cancel_event, pause_event=pause_event)

    @staticmethod
    def _safe_delay(delay: Any) -> float:
        try:
            value = float(delay)
        except (TypeError, ValueError, OverflowError):
            return 0.0
        return max(0.0, value) if math.isfinite(value) else 0.0

    def publish_429(self, scope_key: str, delay: float) -> int:
        """Extend a shared cooldown and start a fresh recovery generation."""
        now = self._clock()
        cooldown = min(self._safe_delay(delay), MAX_SHARED_COOLDOWN_SECONDS)
        with self._lock:
            state = self._states.setdefault(scope_key, _GateState())
            state.generation += 1
            state.blocked_until = max(state.blocked_until, now + cooldown)
            state.recovering = True
            state.next_admission = state.blocked_until
            return state.generation

    def wait_for_admission(
        self,
        scope_key: str,
        *,
        cancel_event: Any | None = None,
        budget: TtsRetryBudget | None = None,
        pause_event: Any | None = None,
    ) -> TtsRetryAdmission | None:
        """Wait outside the state lock, rechecking peer cooldown extensions."""
        while True:
            if cancel_event is not None and cancel_event.is_set():
                return None
            now = self._clock()
            if budget is not None:
                budget.ensure_time_remaining("admit a provider request")

            with self._lock:
                state = self._states.get(scope_key)
                if state is None:
                    return TtsRetryAdmission(scope_key, 0)
                ready_at = state.blocked_until
                if state.recovering:
                    ready_at = max(ready_at, state.next_admission)
                if now >= ready_at:
                    generation = state.generation
                    if state.recovering:
                        state.next_admission = now + 1.0
                    return TtsRetryAdmission(scope_key, generation)
                delay = ready_at - now

            if budget is not None:
                remaining = budget.ensure_time_remaining("wait for provider admission")
                if delay >= remaining:
                    raise TtsRetryBudgetExceeded(
                        "The TTS retry budget cannot accommodate the provider's "
                        "shared rate-limit cooldown."
                    )
            waited = (
                self._waiter(delay, cancel_event)
                if pause_event is None
                else self._waiter(delay, cancel_event, pause_event)
            )
            if not waited:
                return None
            if budget is not None and budget.remaining_seconds() <= 0:
                raise TtsRetryBudgetExceeded(
                    "The TTS retry budget expired while waiting for provider admission."
                )

    def record_success(self, admission: TtsRetryAdmission) -> None:
        """Restore normal concurrency only after a current-generation success."""
        with self._lock:
            state = self._states.get(admission.scope_key)
            if state is None or state.generation != admission.generation:
                return
            if state.recovering:
                state.blocked_until = 0.0
                state.next_admission = 0.0
                state.recovering = False

    def clear(self) -> None:
        """Clear process-local state; intended for isolated tests and shutdown."""
        with self._lock:
            self._states.clear()
