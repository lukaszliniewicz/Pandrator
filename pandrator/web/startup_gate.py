"""The application ``serve`` listens with while its database is prepared.

A server opens and migrates the whole database before it can build the API,
which on a large installation takes minutes. This gate binds the port at once
and answers with a small holding application in the meantime, so that the
Manager finds a healthy server within seconds and a browser gets a page that
opens the app when it is ready. From :meth:`StartupGate.open` on, every
request goes to the app itself.

The Manager opens a browser with a sign-in token it asks the server for. The
gate checks the Manager's credential and hands out a token at once, which the
app registers when it opens, so the browser waits on the progress page and
arrives signed in.
"""

from __future__ import annotations

import json
import secrets
import threading
import time
from collections.abc import Callable, Iterable
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Any
from wsgiref.types import StartResponse, WSGIApplication, WSGIEnvironment

from werkzeug.exceptions import SecurityError
from werkzeug.wrappers import Response
from werkzeug.wsgi import get_host

from pandrator.runtime import startup_status
from pandrator.version import PANDRATOR_VERSION

from .api import DEFAULT_TRUSTED_HOSTS
from .auth import ALL_SCOPES, BOOTSTRAP_TOKEN_SECONDS
from .manager_credential import manager_credential_refusal

# What the app's error envelope says while the app itself cannot answer.
STARTING_CODE = "starting"
STARTING_MESSAGE = (
    "Pandrator is getting ready (its library is being prepared). "
    "Try again in a moment."
)
WAITING_TEXT = "Pandrator is getting ready."
RETRY_AFTER_SECONDS = "5"

MANAGER_BROWSER_BOOTSTRAP_PATH = "/api/v1/auth/manager-browser-bootstrap"
# Each one is a click on Open in the Manager; more waiting than this is noise.
PENDING_BROWSER_TOKENS = 16

# The page's own assets, which the app serves from its built frontend too.
ASSET_TYPES = {
    "/favicon-32.png": "image/png",
    "/pandrator-logo.webp": "image/webp",
}

# The page runs its own inline script and loads nothing but itself and its two
# images, so it needs no further permission.
PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; "
        "script-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; "
        "form-action 'none'; frame-ancestors 'none'"
    ),
}
STARTING_HEADERS = {"Retry-After": RETRY_AFTER_SECONDS, "Cache-Control": "no-store"}
WAITING_HEADERS = {"Retry-After": RETRY_AFTER_SECONDS}


@cache
def startup_page() -> bytes:
    """The holding page, read from the package once, on first use."""

    return resources.files("pandrator.web").joinpath("startup_page.html").read_bytes()


def elapsed_s(started_at: Any) -> float | None:
    """Seconds since a record began, to a tenth, or nothing without a start."""

    if not isinstance(started_at, (int, float)):
        return None
    return round(time.time() - float(started_at), 1)


def startup_payload(record: dict[str, Any] | None, *, remote: bool) -> dict[str, Any]:
    """What the page renders, from the record or from a server with none yet."""

    source: dict[str, Any] = (
        record if record is not None else {"phase": startup_status.PREPARING}
    )
    started_at = source.get("started_at")
    return {
        "phase": source.get("phase"),
        "step": source.get("step"),
        "step_index": source.get("step_index"),
        "step_count": source.get("step_count"),
        "detail": source.get("detail"),
        "started_at": started_at,
        "elapsed_s": elapsed_s(started_at),
        # A path or a message is for the computer's own person, not for anyone
        # who can reach a server exposed beyond the loopback interface.
        "error": None if remote else source.get("error"),
    }


class StartupGate:
    """The WSGI application ``serve`` serves until the app has been built."""

    def __init__(
        self,
        *,
        trusted_hosts: list[str],
        remote: bool,
        static_dir: Path,
        database_name: str,
        manager_handoff: bool = False,
    ) -> None:
        self._trusted_hosts = list(trusted_hosts) or list(DEFAULT_TRUSTED_HOSTS)
        self.remote = remote
        self.static_dir = Path(static_dir)
        self.database_name = database_name
        # Off behind a proxy, where the peer address is the proxy's.
        self.manager_handoff = manager_handoff
        self._app: WSGIApplication | None = None
        self._lock = threading.Lock()
        self._pending_browser_tokens: list[str] = []

    @property
    def app(self) -> WSGIApplication | None:
        """The app, once preparation has built it."""

        return self._app

    def open(
        self,
        app: WSGIApplication,
        *,
        grant_pending: Callable[[list[str]], None] | None = None,
    ) -> None:
        """Serve the app from now on.

        ``grant_pending`` registers the browser tokens handed out meanwhile.
        It runs under the gate's lock, so no handoff falls between it and the
        app.
        """

        with self._lock:
            pending = list(self._pending_browser_tokens)
            self._pending_browser_tokens.clear()
            if pending and grant_pending is not None:
                grant_pending(pending)
            self._app = app

    def __call__(
        self, environ: WSGIEnvironment, start_response: StartResponse
    ) -> Iterable[bytes]:
        app = self._app
        if app is not None:
            return app(environ, start_response)
        return self._hold(environ, start_response)

    def _hold(
        self, environ: WSGIEnvironment, start_response: StartResponse
    ) -> Iterable[bytes]:
        try:
            # The same host rule the app applies to every request it serves.
            get_host(environ, trusted_hosts=self._trusted_hosts)
        except SecurityError:
            return self._send(
                environ,
                start_response,
                Response("Bad host.", status=400, mimetype="text/plain"),
            )

        method = str(environ.get("REQUEST_METHOD") or "GET")
        path = str(environ.get("PATH_INFO") or "/")
        read = method in {"GET", "HEAD"}
        if read and path == "/api/v1/health":
            return self._send(environ, start_response, self._health())
        if (
            self.manager_handoff
            and method == "POST"
            and path == MANAGER_BROWSER_BOOTSTRAP_PATH
        ):
            return self._manager_browser_handoff(environ, start_response)
        if path.startswith("/api/"):
            return self._send(environ, start_response, self._starting())
        if read and path in ASSET_TYPES:
            return self._send(environ, start_response, self._asset(path))
        if read and self._is_page_path(path):
            return self._send(
                environ,
                start_response,
                Response(startup_page(), mimetype="text/html", headers=PAGE_HEADERS),
            )
        return self._send(
            environ,
            start_response,
            Response(
                WAITING_TEXT,
                status=503,
                mimetype="text/plain",
                headers=WAITING_HEADERS,
            ),
        )

    def _health(self) -> Response:
        record = startup_status.current()
        phase = record.get("phase") if record is not None else startup_status.PREPARING
        failed = phase == startup_status.FAILED
        return Response(
            json.dumps(
                {
                    "status": "ok",
                    "service": "pandrator",
                    "version": PANDRATOR_VERSION,
                    "protocol_version": "v1",
                    "database": self.database_name,
                    "migration": "failed" if failed else "running",
                    "ready": False,
                    "startup": startup_payload(record, remote=self.remote),
                }
            ),
            mimetype="application/json",
            headers={"Cache-Control": "no-store"},
        )

    def _manager_browser_handoff(
        self, environ: WSGIEnvironment, start_response: StartResponse
    ) -> Iterable[bytes]:
        """A browser token for the Manager, redeemable once the app is open."""

        refusal = manager_credential_refusal(
            environ.get("REMOTE_ADDR"), str(environ.get("HTTP_AUTHORIZATION") or "")
        )
        if refusal is not None:
            code, message, status = refusal
            return self._send(
                environ, start_response, self._error(code, message, status)
            )
        token = secrets.token_urlsafe(32)
        with self._lock:
            app = self._app
            if app is None:
                self._pending_browser_tokens.append(token)
                del self._pending_browser_tokens[:-PENDING_BROWSER_TOKENS]
        if app is not None:
            # Opened since the request arrived: the app answers it.
            return app(environ, start_response)
        return self._send(
            environ,
            start_response,
            Response(
                json.dumps(
                    {
                        "token": token,
                        "expires_in_seconds": BOOTSTRAP_TOKEN_SECONDS,
                        "scopes": sorted(ALL_SCOPES),
                    }
                ),
                mimetype="application/json",
                headers={"Cache-Control": "no-store"},
            ),
        )

    @classmethod
    def _starting(cls) -> Response:
        """The API's own error shape, for a client that will ask again."""

        return cls._error(STARTING_CODE, STARTING_MESSAGE, 503, STARTING_HEADERS)

    @staticmethod
    def _error(
        code: str, message: str, status: int, headers: dict[str, str] | None = None
    ) -> Response:
        """An error in the app's envelope."""

        return Response(
            json.dumps(
                {
                    "error": {
                        "code": code,
                        "message": message,
                        "details": None,
                        "request_id": "",
                    }
                }
            ),
            status=status,
            mimetype="application/json",
            headers=headers,
        )

    def _asset(self, path: str) -> Response:
        asset = self.static_dir / Path(path).name
        if not asset.is_file():
            return Response("Not found.", status=404, mimetype="text/plain")
        return Response(asset.read_bytes(), mimetype=ASSET_TYPES[path])

    @staticmethod
    def _is_page_path(path: str) -> bool:
        """The root and every client-side route: a path with no file suffix."""

        return "." not in path.rstrip("/").rsplit("/", 1)[-1]

    @staticmethod
    def _send(
        environ: WSGIEnvironment, start_response: StartResponse, response: Response
    ) -> Iterable[bytes]:
        return response(environ, start_response)
