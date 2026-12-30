"""Shared, API-safe dispatch failure type kept in a neutral leaf module."""

from __future__ import annotations

from typing import Any


class DispatchError(RuntimeError):
    """A bounded, API-safe failure from the dispatch state machine."""

    def __init__(
        self,
        code: str,
        message: str,
        status: int = 409,
        *,
        retryable: bool = False,
        details: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = int(status)
        self.retryable = bool(retryable)
        self.details = details
