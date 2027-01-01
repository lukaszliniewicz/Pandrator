"""The Manager lets a passage end before it ends Pandrator."""

from __future__ import annotations

import io
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest import mock

import pytest

from pandrator_manager import application_work, cli
from pandrator_manager.api import create_api
from pandrator_manager.application import create_application
from pandrator_manager.application_runtime import ApplicationRuntime
from pandrator_manager.application_work import ApplicationWork, stop_warning
from pandrator_manager.context import CancellationToken
from pandrator_manager.errors import CancellationRequested
from pandrator_manager.network import EndpointExposure
from pandrator_manager.runtime_specs import PANDRATOR_API_SERVICE, PANDRATOR_WORKER_SERVICE
from tests.test_manager_application_runtime import _specs as application_specs
from tests.test_manager_application_runtime import _Supervisor as ApplicationSupervisor

NARRATION = {
    "kind": "generation.run",
    "label": "Narration",
    "project": "Film",
    "progress": 0.43,
    "pauses": True,
}
EXPORT = {
    "kind": "export.create",
    "label": "Export",
    "project": None,
    "progress": 0.1,
    "pauses": False,
}


class Pandrator:
    """Stands in for the application: answers the Manager, and speaks for a while."""

    def __init__(self) -> None:
        self.items: list[dict] = []
        self.passage_ends_after = 0
        self.known = True
        self.asked: list[tuple[str, dict | None]] = []
        pandrator = self

        class Answer(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self._answer(None)

            def do_POST(self) -> None:
                self._answer(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))

            def _answer(self, body: dict | None) -> None:
                assert self.headers["Authorization"] == "Bearer the-secret"
                name = self.path.removeprefix("/api/v1/running-work").strip("/") or "look"
                pandrator.asked.append((name, body))
                looks = sum(asked == "look" for asked, _ in pandrator.asked)
                if name == "look" and looks >= pandrator.passage_ends_after:
                    pandrator.items = [item for item in pandrator.items if not item["pauses"]]
                content = json.dumps({"items": pandrator.items}).encode()
                self.send_response(200 if pandrator.known else 404)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            def log_message(self, format: str, *args) -> None:
                del format, args

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Answer)
        self.running = {PANDRATOR_API_SERVICE, PANDRATOR_WORKER_SERVICE}
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def snapshot(self, *, wait_seconds: float = -1) -> list[SimpleNamespace]:
        assert wait_seconds == 0, "a question must not wait for a start"
        return [
            SimpleNamespace(
                id=service_id,
                endpoint=f"http://127.0.0.1:{self.server.server_port}",
                process=object() if service_id in self.running else None,
            )
            for service_id in (PANDRATOR_API_SERVICE, PANDRATOR_WORKER_SERVICE)
        ]

    def names(self) -> list[str]:
        return [name for name, _body in self.asked]


@pytest.fixture
def pandrator():
    stand_in = Pandrator()
    yield stand_in
    stand_in.server.shutdown()
    stand_in.server.server_close()


@pytest.fixture
def work(pandrator):
    return ApplicationWork(pandrator, "the-secret")


def test_a_passage_ends_before_pandrator_is_ended(pandrator, work):
    pandrator.items, pandrator.passage_ends_after = [NARRATION], 2
    said = []

    work.pause(goes_on=False, report=said.append)

    assert pandrator.items == []
    assert pandrator.names() == ["pause", "look", "look"]
    assert pandrator.asked[0][1]["goes_on"] is False
    # The queue starts by itself again if the Manager is ended in between.
    assert pandrator.asked[0][1]["hold_seconds"] > application_work.WAIT_SECONDS
    assert said[0].startswith("Narration of “Film” (43 %): waiting for the end of the passage")


def test_other_work_is_not_waited_for(pandrator, work):
    pandrator.items, pandrator.passage_ends_after = [EXPORT], 99
    with work.paused(goes_on=True):
        assert pandrator.names() == ["pause"]
    assert pandrator.names() == ["pause", "continue"]


def test_the_wait_has_an_end(pandrator, work, monkeypatch):
    monkeypatch.setattr(application_work, "WAIT_SECONDS", 1.5)
    pandrator.items, pandrator.passage_ends_after = [NARRATION], 99
    began = time.monotonic()
    with work.paused(goes_on=False):
        assert time.monotonic() - began < 30


def test_a_second_request_ends_the_wait(pandrator, work):
    pandrator.items, pandrator.passage_ends_after = [NARRATION], 999
    began = time.monotonic()
    threading.Timer(0.5, work.hurry).start()
    with work.paused(goes_on=False):
        assert time.monotonic() - began < application_work.WAIT_SECONDS / 2


def test_a_stop_that_fails_lets_pandrator_go_on(pandrator, work):
    with pytest.raises(RuntimeError, match="does not end"), work.paused(goes_on=False):
        raise RuntimeError("The service does not end.")
    assert pandrator.names() == ["pause", "continue"]


def test_an_update_can_be_canceled_while_it_waits(pandrator, work):
    pandrator.items, pandrator.passage_ends_after = [NARRATION], 999
    cancellation = CancellationToken()
    threading.Timer(0.5, cancellation.request).start()
    with pytest.raises(CancellationRequested):
        work.pause(goes_on=True, cancellation=cancellation)
    # It was not stopped, so no start follows after which it would go on by itself.
    assert pandrator.names()[-1] == "continue"


@pytest.mark.parametrize("state", ["older", "stopped", "without a worker"])
def test_nothing_holds_a_stop_that_nobody_can_answer(pandrator, work, state):
    pandrator.items, pandrator.passage_ends_after = [NARRATION], 999
    if state == "older":
        pandrator.known = False
    elif state == "stopped":
        pandrator.running = set()
    else:
        pandrator.running = {PANDRATOR_API_SERVICE}
    began = time.monotonic()
    with work.paused(goes_on=False):
        assert time.monotonic() - began < application_work.WAIT_SECONDS / 2
    assert pandrator.names().count("look") == 0


def test_a_plan_says_what_pauses_and_what_is_lost():
    assert stop_warning([]) is None
    noted = {**NARRATION, "note": "the stages after it have to be started again"}
    assert "(43 %); the stages after it have" in str(stop_warning([noted]))
    said = stop_warning([NARRATION, EXPORT])
    assert said is not None
    assert "Narration of “Film” (43 %). It pauses" in said
    assert "Export (10 %). This is broken off" in said


class Terminal(io.StringIO):
    def __init__(self, text: str = "", *, person: bool = True) -> None:
        super().__init__(text)
        self._person = person

    def isatty(self) -> bool:
        return self._person


@pytest.mark.parametrize(
    ("items", "answer", "person", "services", "goes_on"),
    [
        ([EXPORT], "y\n", True, [], True),
        ([EXPORT], "\n", True, [], False),
        ([EXPORT], "", True, ["pandrator.worker"], False),
        # An engine is not Pandrator, a pause loses nothing, and a script is not asked.
        ([EXPORT], "", True, ["kokoro"], True),
        ([NARRATION], "", True, [], True),
        ([EXPORT], "", False, [], True),
    ],
)
def test_the_command_line_asks_only_a_person(monkeypatch, items, answer, person, services, goes_on):
    monkeypatch.setattr(cli.sys, "stdin", Terminal(answer, person=person))
    monkeypatch.setattr(cli.sys, "stderr", Terminal())
    client = SimpleNamespace(running_work=lambda: items)
    args = SimpleNamespace(runtime_action="stop", services=services)
    assert cli._may_interrupt(client, args) is goes_on


class StoppableSupervisor(ApplicationSupervisor):
    def starting_names(self) -> set[str]:
        return set()

    def request_stop(self, _names) -> None:
        pass


def test_a_person_sees_the_work_and_can_end_the_wait(pandrator, tmp_path):
    application = create_application(tmp_path)
    application.instance_id = "work-test"
    supervisor = StoppableSupervisor(running={PANDRATOR_API_SERVICE, PANDRATOR_WORKER_SERVICE})
    port = pandrator.server.server_port
    for spec in application_specs(application.context.layout, exposure=EndpointExposure(port=port)):
        supervisor.replace_spec(spec)
    api = create_api(application, supervisor, client_secret="the-secret")
    pandrator.items, pandrator.passage_ends_after = [NARRATION, EXPORT], 999

    def ask(method: str, path: str, key: str = "") -> dict:
        response = api.test_client().open(
            path,
            method=method,
            json={} if method == "POST" else None,
            headers={"Authorization": "Bearer the-secret", "Idempotency-Key": key},
        )
        assert response.status_code == 200, response.get_json()
        return response.get_json()

    assert ask("GET", "/v1/application/work") == {
        "items": [NARRATION, EXPORT],
        "wait_seconds": application_work.WAIT_SECONDS,
    }
    with mock.patch.object(ApplicationRuntime, "ensure_application_installed"):
        stop = threading.Thread(target=ask, args=("POST", "/v1/runtime/stop", "stop"), daemon=True)
        stop.start()
        deadline = time.monotonic() + 30
        while "pause" not in pandrator.names():
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert supervisor.stopped == []
        ask("POST", "/v1/application/work/end-wait", "end")
        stop.join(application_work.WAIT_SECONDS / 2)
    assert not stop.is_alive()
    assert set(supervisor.stopped) == {PANDRATOR_API_SERVICE, PANDRATOR_WORKER_SERVICE}
