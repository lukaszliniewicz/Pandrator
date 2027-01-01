"""Borrowed transport contract for application domain request builders."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


def workspace_parameters(value: object) -> dict[str, str]:
    """Validate a workspace scope for fixed-route application requests."""

    if value is None:
        return {}
    if not isinstance(value, str):
        raise ValueError(
            "workspace_id must be a normalized nonblank string of at most 80 characters."
        )
    if not value.strip() or value != value.strip() or len(value) > 80:
        raise ValueError(
            "workspace_id must be a normalized nonblank string of at most 80 characters."
        )
    return {"workspace_id": value}


#: A preview changes nothing, but the first one in a language takes a while.
PREVIEW_TIMEOUT_SECONDS = 45.0


class ApplicationRequests(ABC):
    timeout_seconds: float

    @abstractmethod
    def _request_json(
        self,
        path: str,
        *,
        method: str = "GET",
        read_only_operation: bool = False,
        authenticated: bool = True,
        parameters: dict[str, Any] | list[tuple[str, Any]] | None = None,
        body: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        if_match_revision: int | str | None = None,
        maximum_body_bytes: int = 512 * 1024,
        maximum_response_bytes: int | None = None,
        request_timeout_seconds: float | None = None,
        request_timeout_limit_seconds: float = 120.0,
        _allow_retry: bool = True,
        _recover_lost_answer: bool = True,
    ) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def _request_binary_json(
        self,
        path: str,
        *,
        method: str,
        body: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
        parameters: dict[str, str] | None = None,
        replay_safe: bool = False,
        _allow_retry: bool = True,
    ) -> dict[str, Any]:
        raise NotImplementedError
