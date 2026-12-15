"""Forwarded headers through a real waitress server: believed from a loopback proxy only.

``serve --proxy-hops`` puts the app behind a reverse proxy (a tunnel or nginx on the
same machine). The app reads ``X-Forwarded-*`` through ``ProxyFix``; waitress must
pass those headers on from the loopback proxy and from nobody else.
"""

from __future__ import annotations

import json
import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from flask import Flask, jsonify, request
from waitress import wasyncore

from pandrator.web import api_server
from pandrator.web.api import create_app
from tests.web_test_support import prepare_web_test_data_root

WAIT_SECONDS = 10
FORWARDED = {"X-Forwarded-For": "203.0.113.9", "X-Forwarded-Proto": "https"}


def _probe() -> Any:
    return jsonify(
        remote_addr=request.remote_addr,
        secure=request.is_secure,
        forwarded_for=request.headers.get("X-Forwarded-For"),
    )


@pytest.fixture
def app_factory(tmp_path: Path) -> Iterator[Any]:
    apps: list[Flask] = []

    def build(proxy_hops: int) -> Flask:
        data_root = tmp_path / f"hops-{proxy_hops}-{len(apps)}"
        prepare_web_test_data_root(data_root)
        app = create_app(
            data_root=data_root,
            testing=True,
            background_maintenance=False,
            proxy_hops=proxy_hops,
        )
        # Routes must exist before the app handles its first request.
        app.add_url_rule("/api/v1/proxy-trust-probe", "proxy_trust_probe", _probe)
        apps.append(app)
        return app

    yield build

    for app in apps:
        app.extensions["pandrator"]["database"].dispose()


@contextmanager
def _serving(app: Flask, *, host: str, trust_loopback_proxy: bool) -> Iterator[int]:
    socket_map: dict[int, Any] = {}
    server = api_server.create_api_server(
        app,
        socket_map,
        trust_loopback_proxy=trust_loopback_proxy,
        host=host,
        port=0,
        threads=2,
    )
    stop = threading.Event()

    def serve() -> None:
        while not stop.is_set():
            wasyncore.loop(timeout=0.02, map=socket_map, count=1)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield int(server.effective_port)
    finally:
        stop.set()
        thread.join(WAIT_SECONDS)
        server.task_dispatcher.shutdown(cancel_pending=True, timeout=WAIT_SECONDS)
        server.close()


def _get(address: str, port: int, path: str) -> dict[str, Any]:
    """One request with the forwarded headers a tunnel would add, read to the end."""

    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as client:
        client.settimeout(WAIT_SECONDS)
        client.connect((address, port))
        headers = "".join(f"{name}: {value}\r\n" for name, value in FORWARDED.items())
        client.sendall(
            f"GET {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n{headers}\r\n".encode(
                "ascii"
            )
        )
        response = b""
        while chunk := client.recv(65536):
            response += chunk
    head, _, body = response.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 200"), head
    return json.loads(body)


def _non_loopback_address() -> str | None:
    """This machine's address on its default route; connecting a UDP socket sends nothing."""

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))
        except OSError:
            return None
        address = str(probe.getsockname()[0])
    return None if address.startswith("127.") or address == "0.0.0.0" else address


def test_a_loopback_proxy_says_who_the_client_is(app_factory) -> None:
    with _serving(app_factory(1), host="127.0.0.1", trust_loopback_proxy=True) as port:
        seen = _get("127.0.0.1", port, "/api/v1/proxy-trust-probe")
        status = _get("127.0.0.1", port, "/api/v1/auth/status")

    assert seen == {"remote_addr": "203.0.113.9", "secure": True, "forwarded_for": "203.0.113.9"}
    assert status["remote_access"] is True
    assert status["secure_transport"] is True


def test_an_ipv6_loopback_proxy_is_trusted_too(app_factory) -> None:
    if not socket.has_ipv6:
        pytest.skip("IPv6 is not available")
    try:
        serving = _serving(app_factory(1), host="::1", trust_loopback_proxy=True)
        port = serving.__enter__()
    except OSError:
        pytest.skip("::1 cannot be bound here")
    try:
        seen = _get("::1", port, "/api/v1/proxy-trust-probe")
    finally:
        serving.__exit__(None, None, None)

    assert seen["remote_addr"] == "203.0.113.9"
    assert seen["secure"] is True


def test_without_proxy_hops_forwarded_headers_are_ignored(app_factory) -> None:
    # What `serve` runs without --proxy-hops: no trust, waitress's own clearing.
    with _serving(app_factory(0), host="127.0.0.1", trust_loopback_proxy=False) as port:
        seen = _get("127.0.0.1", port, "/api/v1/proxy-trust-probe")
        status = _get("127.0.0.1", port, "/api/v1/auth/status")

    assert seen == {"remote_addr": "127.0.0.1", "secure": False, "forwarded_for": None}
    assert status["remote_access"] is False
    assert status["secure_transport"] is False


def test_a_peer_that_is_not_loopback_cannot_claim_to_be_a_proxy(app_factory) -> None:
    address = _non_loopback_address()
    if address is None:
        pytest.skip("no non-loopback address to connect from")
    with _serving(app_factory(1), host="0.0.0.0", trust_loopback_proxy=True) as port:
        seen = _get(address, port, "/api/v1/proxy-trust-probe")

    assert seen == {"remote_addr": address, "secure": False, "forwarded_for": None}


@pytest.mark.parametrize(
    ("peer", "kept"),
    [
        ("127.0.0.1", True),
        ("127.0.0.2", True),
        ("::1", True),
        ("::ffff:127.0.0.1", True),
        ("198.51.100.7", False),
        ("2001:db8::7", False),
        ("::ffff:198.51.100.7", False),
        ("", False),
    ],
)
def test_forwarded_headers_survive_only_from_a_loopback_peer(peer: str, kept: bool) -> None:
    received: dict[str, Any] = {}

    def app(environ: dict[str, Any], start_response: Any) -> list[bytes]:
        received.update(environ)
        start_response("204 No Content", [])
        return []

    environ = {
        "REMOTE_ADDR": peer,
        "HTTP_X_FORWARDED_FOR": "203.0.113.9",
        "HTTP_X_FORWARDED_PROTO": "https",
        "HTTP_X_FORWARDED_HOST": "proxy.example",
        "HTTP_X_FORWARDED_PORT": "443",
        "HTTP_X_FORWARDED_BY": "proxy",
        "HTTP_FORWARDED": "for=203.0.113.9;proto=https",
    }
    api_server.keep_loopback_proxy_headers(app)(dict(environ), lambda *_: None)

    forwarded = {key for key in received if key.startswith(("HTTP_X_FORWARDED", "HTTP_FORWARDED"))}
    assert forwarded == ({key for key in environ if key != "REMOTE_ADDR"} if kept else set())
