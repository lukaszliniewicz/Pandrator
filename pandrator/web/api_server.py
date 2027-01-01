"""Waitress adapter that completes active requests after an API termination request."""

from __future__ import annotations

import ipaddress
import signal
import threading
from collections.abc import Callable
from types import FrameType
from typing import Any, cast
from wsgiref.types import WSGIApplication

from waitress import wasyncore
from waitress.channel import HTTPChannel
from waitress.proxy_headers import PROXY_HEADERS, clear_untrusted_headers
from waitress.server import BaseWSGIServer, TcpWSGIServer, create_server

from pandrator.runtime.service_logging import configure_service_logging

from .credentials.manager_credential import is_loopback_address
from .http.abandoned_requests import watches_disconnect

# Waitress stops reading a socket while its request is queued or running unless
# this is at least 1, so a client that gave up would never be noticed.
REQUEST_LOOKAHEAD = 1
# The forwarded headers waitress itself clears from a peer it does not trust.
FORWARDED_HEADERS = tuple(sorted(PROXY_HEADERS))
# The largest request either waitress or Flask accepts. Waitress stores a body
# before anyone is asked who sends it, so larger files go in chunks.
MAX_REQUEST_BODY_BYTES = 1024 * 1024 * 1024


class ReadDisconnectChannel(HTTPChannel):
    """Watch for a departed client only while a read heads the connection's queue.

    A read is a ``GET`` or ``HEAD``, or one of the read-only ``POST`` previews that
    ``abandoned_requests.watches_disconnect`` names.

    With lookahead, waitress reads a connection while its request is queued or
    running, and skips a queued request whose client has left, whatever its
    method. Not reading while a mutation heads the queue leaves that disconnect
    unseen, so the mutation runs to its commit as it did without lookahead. A
    mutation pipelined behind a read can still be dropped with it; clients must
    not pipeline non-idempotent requests (RFC 9112, section 9.3.2).
    """

    def readable(self) -> bool:
        # Relies on waitress internals: the channel's queue is ``self.requests``, and each
        # parsed request has ``command`` and ``path``. A rename of the last two would
        # quietly stop disconnect checks, so tests/test_abandoned_reads.py checks all three
        # against the installed waitress; keep them passing when the waitress range moves.
        try:
            head = self.requests[0]
        except IndexError:
            head = None
        if head is not None and not watches_disconnect(
            getattr(head, "command", None), getattr(head, "path", None)
        ):
            return False
        return super().readable()


def keep_loopback_proxy_headers(application: WSGIApplication) -> WSGIApplication:
    """Pass forwarded headers on only from a reverse proxy on this machine.

    ``serve --proxy-hops`` has the app read ``X-Forwarded-*`` through ``ProxyFix``,
    but waitress clears them from every peer it was not told to trust, so behind a
    local tunnel or reverse proxy each request looked like plain HTTP from
    127.0.0.1. Waitress trusts one exact address; this trusts any loopback peer
    (IPv4, IPv6 or mapped) and clears the headers from every other, as waitress does.
    """

    def application_behind_loopback_proxy(
        environ: dict[str, Any], start_response: Callable[..., Any]
    ) -> Any:
        if not is_loopback_address(environ.get("REMOTE_ADDR")):
            clear_untrusted_headers(environ, FORWARDED_HEADERS)
        return application(environ, start_response)

    return cast(WSGIApplication, application_behind_loopback_proxy)


LOOPBACK = "127.0.0.1"


def _leaves_loopback_out(host: str) -> bool:
    """Whether a server on ``host`` is not reached at 127.0.0.1.

    Manager and the assistants on this computer ask there, and the Manager's
    key is accepted from loopback only. An address of one network leaves it
    out, and so does ``::``, which waitress opens for IPv6 alone.
    """

    try:
        ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        # A name, such as localhost, is looked up by waitress.
        return False
    return host not in {LOOPBACK, "0.0.0.0"}


def create_api_server(
    application: WSGIApplication,
    socket_map: dict[int, Any],
    *,
    trust_loopback_proxy: bool = False,
    loopback_too: bool = False,
    **adjustments: Any,
):
    """Create the waitress server the API and its timing harness share.

    With ``loopback_too`` it listens on 127.0.0.1 as well, if its address
    leaves that out.
    """

    if trust_loopback_proxy:
        # This wrapper decides which peers' forwarded headers survive; waitress's
        # own clearing would remove them from the loopback proxy too.
        application = keep_loopback_proxy_headers(application)
        adjustments["clear_untrusted_proxy_headers"] = False
    adjustments.setdefault("max_request_body_size", MAX_REQUEST_BODY_BYTES)
    adjustments["channel_request_lookahead"] = REQUEST_LOOKAHEAD
    server = create_server(application, map=socket_map, **adjustments)
    if (
        loopback_too
        and _leaves_loopback_out(str(adjustments["host"]))
        and isinstance(server, TcpWSGIServer)
        and server.socket is not None
    ):
        try:
            # It shares the map and the threads, so it is served and closed with the first.
            TcpWSGIServer(
                application,
                map=socket_map,
                dispatcher=server.task_dispatcher,
                # Port 0 means any free one, and both have to have the same.
                **{**adjustments, "host": LOOPBACK, "port": server.socket.getsockname()[1]},
            )
        except OSError:
            close_waitress_connections(socket_map)
            server.task_dispatcher.shutdown()
            raise
    # Each listener registered itself in the map; give them the read-only watch.
    for dispatcher in socket_map.values():
        if isinstance(dispatcher, BaseWSGIServer):
            dispatcher.channel_class = ReadDisconnectChannel
    return server


def close_waitress_connections(channels: dict[int, wasyncore.dispatcher]) -> None:
    # HTTPChannel.close() does not wake writers waiting on the output condition.
    # Notify them before closing the remaining listener/trigger descriptors.
    for channel in list(channels.values()):
        if isinstance(channel, HTTPChannel):
            channel.handle_close()
    # Waitress's stubs describe sockets here; its native map holds dispatchers.
    close_all = cast(Callable[[dict[int, wasyncore.dispatcher]], None], wasyncore.close_all)
    close_all(channels)


class ApiShutdownIncomplete(RuntimeError):
    """Request shutdown failed, so application resources must remain owned."""


def serve_api(
    app: WSGIApplication,
    *,
    host: str,
    port: int,
    threads: int,
    url_scheme: str,
    trust_loopback_proxy: bool = False,
    loopback_too: bool = False,
    on_listening: Callable[[], None] | None = None,
    stop_event: threading.Event | None = None,
) -> None:
    """Disconnect clients and wait for active native tasks to finish on shutdown."""

    configure_service_logging()
    # Waitress stores heterogeneous dispatchers despite its socket-only map annotations.
    socket_map: dict[int, Any] = {}
    server = create_api_server(
        app,
        socket_map,
        host=host,
        port=port,
        threads=threads,
        url_scheme=url_scheme,
        trust_loopback_proxy=trust_loopback_proxy,
        loopback_too=loopback_too,
    )
    if on_listening is not None:
        # The port is held from here on, so the caller can say so and start the
        # work that will answer on it.
        on_listening()
    for dispatcher in list(socket_map.values()):
        if isinstance(dispatcher, BaseWSGIServer):
            dispatcher.print_listen("Serving on http://{}:{}")
    requested = False

    def request_stop(_signum: int, _frame: FrameType | None) -> None:
        nonlocal requested
        requested = True

    previous = signal.signal(signal.SIGTERM, request_stop)
    try:
        try:
            while (
                socket_map
                and not requested
                and not (stop_event is not None and stop_event.is_set())
            ):
                wasyncore.loop(
                    timeout=0.1,
                    map=socket_map,
                    count=1,
                    use_poll=server.adj.asyncore_use_poll,
                )
        except (KeyboardInterrupt, SystemExit):
            pass
        finally:
            try:
                try:
                    close_waitress_connections(socket_map)
                finally:
                    # The native deadline supports floats unlike the installed integer-only stub.
                    shutdown = cast(Callable[..., bool], server.task_dispatcher.shutdown)
                    shutdown(cancel_pending=True, timeout=float("inf"))
            except BaseException as error:
                raise ApiShutdownIncomplete(
                    "API request shutdown did not complete; application resources remain owned."
                ) from error
    finally:
        signal.signal(signal.SIGTERM, previous)
