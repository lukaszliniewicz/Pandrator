"""Requests to one Pandrator, side by side."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import requests
from requests.cookies import RequestsCookieJar

from ..errors import PandratorMcpError
from ..targets import ResolvedTarget
from ..transport import PinnedAddressAdapter

#: Connections kept open for the next request. More may be in use at a time.
_KEPT_CONNECTIONS = 4


@dataclass(frozen=True, eq=False)
class LocalSignIn:
    """What signing in to a local Pandrator gave.

    A request keeps the one it started with. A rejected one is dropped only if it is
    still the current one, so a slow request cannot discard a newer sign-in.
    """

    cookies: RequestsCookieJar
    csrf_token: str | None


class Connections:
    """Give each request a session of its own, so that none waits for another.

    They share one adapter, which connects only to the addresses the network policy has
    approved and keeps a few connections. ``session`` signs in. A caller that brings one
    has its requests sent on it as well.
    """

    def __init__(
        self,
        session: requests.Session | None,
        session_factory: Callable[[], requests.Session],
    ) -> None:
        self.session = session or requests.Session()
        self.session.trust_env = False
        self._brought = session is not None
        self._session_factory = session_factory
        self._adapter: PinnedAddressAdapter | None = None
        self._guard = threading.Lock()

    def _pin(self, session: requests.Session, target: ResolvedTarget) -> requests.Session:
        endpoint = target.application
        with self._guard:
            adapter = self._adapter
            if (
                adapter is None
                or adapter.origin != endpoint.origin
                or set(adapter.addresses) != set(endpoint.addresses)
            ):
                # The one before is only let go: a request that has it already still needs
                # it, and its connections close with the last of these.
                adapter = self._adapter = PinnedAddressAdapter(
                    endpoint.origin, endpoint.addresses, connections=_KEPT_CONNECTIONS
                )
        if isinstance(session, requests.Session):
            session.mount(f"{endpoint.origin}/", adapter)
        return session

    def for_signing_in(self, target: ResolvedTarget) -> requests.Session:
        return self._pin(self.session, target)

    def for_request(self, target: ResolvedTarget, sign_in: LocalSignIn | None) -> requests.Session:
        if self._brought:
            return self._pin(self.session, target)
        return self.for_stream(target, sign_in)

    def for_stream(self, target: ResolvedTarget, sign_in: LocalSignIn | None) -> requests.Session:
        """A session of its own in any case. It needs no closing: the adapter outlives it."""

        session = self._session_factory()
        session.trust_env = False
        if sign_in is not None:
            session.cookies.update(sign_in.cookies)
        return self._pin(session, target)

    def close(self) -> None:
        self.session.close()
        with self._guard:
            if self._adapter is not None:
                self._adapter.close()


def transport_options(target: ResolvedTarget) -> dict[str, Any]:
    """What every request to this target has in common."""

    proxy = target.application.proxy_origin
    return {
        "allow_redirects": False,
        "stream": True,
        "verify": target.application.ca_bundle or True,
        "proxies": {"http": proxy, "https": proxy} if proxy else {},
    }


def refuse_redirect(response: requests.Response) -> None:
    if 300 <= response.status_code < 400:
        response.close()
        raise PandratorMcpError(
            "network_policy_denied",
            "Pandrator target redirects are not allowed.",
        )


def read_answer(response: requests.Response, maximum_bytes: int) -> bytes:
    """The whole answer, up to a limit; the connection is free afterwards."""

    chunks: list[bytes] = []
    size = 0
    try:
        for chunk in response.iter_content(chunk_size=64 * 1024):
            size += len(chunk)
            if size > maximum_bytes:
                raise PandratorMcpError(
                    "response_too_large",
                    "The Pandrator response exceeded the configured size limit.",
                    details={"status": response.status_code},
                )
            chunks.append(chunk)
    finally:
        response.close()
    return b"".join(chunks)
