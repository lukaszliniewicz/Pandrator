"""Several assistants share one client of Pandrator, and none waits for another."""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from pandrator_mcp import transport
from pandrator_mcp.clients.application import ApplicationClient
from pandrator_mcp.credentials import CredentialResolver
from pandrator_mcp.errors import PandratorMcpError
from pandrator_mcp.network_policy import NetworkPolicy, TargetMode
from pandrator_mcp.targets import TargetProfile, TargetRegistry


class Pandrator:
    """A small server that knows one signed-in session at a time."""

    def __init__(self) -> None:
        self.session = "none"
        self.release = threading.Event()
        self.waiting = threading.Event()
        self.requests: list[tuple[str, str]] = []
        self.connections: set[tuple[str, int]] = set()
        self.open: list[socket.socket] = []
        house = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True  # as waitress

            def setup(self) -> None:
                super().setup()
                house.open.append(self.connection)

            def answer(self) -> None:
                house.connections.add(self.client_address)
                house.requests.append((self.command, self.path))
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path == "/api/v1/slow":
                    house.waiting.set()
                    house.release.wait(60)
                known = f"pandrator_session={house.session}" in str(self.headers.get("Cookie"))
                body = json.dumps({"path": self.path} if known else {"error": "expired"}).encode()
                self.send_response(200 if known else 401)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = answer

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    def stop(self) -> None:
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
        for connection in self.open:
            with suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)


class House:
    """The Manager's part: it says where Pandrator is, and signs in."""

    def __init__(self, start: Callable[[], Pandrator]) -> None:
        self.start = start
        self.pandrator = start()
        self.asked = 0
        self.sign_ins = 0
        registry = TargetRegistry(
            [TargetProfile(name="local", mode=TargetMode.LOCAL_MANAGED, workspace="/house")],
            network_policy=NetworkPolicy(lambda _host, _port: ("127.0.0.1",)),
            local_discovery=self.discover,
        )
        self.client = ApplicationClient(
            registry.bind("local"), CredentialResolver(()), local_bootstrap=self.sign_in
        )

    def discover(self, _profile: TargetProfile) -> tuple[str, str]:
        self.asked += 1
        return self.pandrator.origin, "manager"

    def sign_in(self, _target: Any, session: Any) -> str:
        time.sleep(0.05)
        self.sign_ins += 1
        self.pandrator.session = f"session-{self.sign_ins}"
        session.cookies.set("pandrator_session", self.pandrator.session, domain="127.0.0.1")
        return "csrf"

    def get(self, path: str) -> dict[str, Any]:
        return self.client._request_json(f"/api/v1/{path}")


@pytest.fixture
def house() -> Iterator[House]:
    started: list[Pandrator] = []

    def start() -> Pandrator:
        started.append(Pandrator())
        return started[-1]

    yield House(start)
    for server in started:
        server.stop()


def test_a_slow_request_holds_up_nobody(house: House) -> None:
    house.get("first")
    with ThreadPoolExecutor(2) as threads:
        slow = threads.submit(house.get, "slow")
        assert house.pandrator.waiting.wait(30)
        # Answered while the slow one is still under way.
        assert threads.submit(house.get, "status").result(timeout=30)["path"] == "/api/v1/status"
        assert not slow.done()
        house.pandrator.release.set()
        assert slow.result(timeout=30)["path"] == "/api/v1/slow"


def test_an_expired_sign_in_is_renewed_once_for_all(house: House) -> None:
    house.get("first")
    house.pandrator.session = "somebody else's"
    ready = threading.Barrier(4)

    def ask(number: int) -> str:
        ready.wait(30)
        return house.get(f"question-{number}")["path"]

    with ThreadPoolExecutor(4) as threads:
        answers = list(threads.map(ask, range(4)))
    assert answers == [f"/api/v1/question-{number}" for number in range(4)]
    assert house.sign_ins == 2


def test_requests_one_after_another_share_a_connection_and_an_address(
    house: House, monkeypatch: pytest.MonkeyPatch
) -> None:
    for number in range(10):
        house.get(f"question-{number}")
    assert len(house.pandrator.connections) == 1
    assert house.asked == 1
    # One that has rested for long is not trusted any more.
    monkeypatch.setattr(transport, "_RESTING_SECONDS", -1.0)
    house.get("later")
    assert len(house.pandrator.connections) == 2


def test_a_pandrator_that_moved_is_found_at_once(house: House) -> None:
    house.get("first")
    before, house.pandrator = house.pandrator, house.start()
    before.stop()
    house.pandrator.session = "session-1"
    answer = house.client._request_json(
        "/api/v1/projects", method="POST", body={"name": "A book"}, idempotency_key="new-book:1"
    )
    assert answer["path"] == "/api/v1/projects"
    assert house.asked == 2
    assert [item for item in house.pandrator.requests if item[0] == "POST"] == [
        ("POST", "/api/v1/projects")
    ]


def test_what_never_left_is_not_of_unknown_fate(
    house: House, monkeypatch: pytest.MonkeyPatch
) -> None:
    house.get("first")
    house.pandrator.stop()
    monkeypatch.setattr(time, "sleep", lambda _seconds: pytest.fail("It asked for the outcome."))
    with pytest.raises(PandratorMcpError) as refused:
        house.client._request_json(
            "/api/v1/projects", method="POST", body={}, idempotency_key="new-book:1"
        )
    assert refused.value.code == "application_unavailable"
    assert refused.value.details == {
        "operation_outcome": "not_delivered",
        "retry_policy": "same_request",
    }
    assert refused.value.retryable
