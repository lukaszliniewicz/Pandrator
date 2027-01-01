"""Somebody who asks why a job failed gets the end of its log, once and without a traceback."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.accounts.execution_actor import HostActor, current_execution_actor
from pandrator.web.api import create_app
from pandrator.web.jobs.jobs import Worker
from pandrator_mcp.schemas import GetWorkInput
from pandrator_mcp.tools.work import get_work
from tests.web_test_support import prepare_web_test_data_root


class Failed:
    """A job that wrote 120 lines and then failed, and the way an assistant reads it."""

    def __init__(self, app: Any, token: str) -> None:
        self.client = app.test_client()
        assert self.client.post("/api/v1/auth/bootstrap", json={"token": token}).status_code == 200
        self.queue = app.extensions["pandrator"]["jobs"]
        self.id = self.queue.enqueue("noop").id

        def fail(_payload: Any, _progress: Any, _cancel: Any) -> dict[str, Any]:
            for number in range(120):
                logging.info("Passage %s of 120 is spoken.", number)
            raise ConnectionRefusedError("The speech service does not answer.")

        assert Worker(self.queue, "worker", {"noop": fail}).run_once()

    def events(self, **query: Any) -> dict[str, Any]:
        answer = self.client.get(f"/api/v1/work/{self.id}/events", query_string=query)
        assert answer.status_code == 200
        return answer.get_json()

    def get_work(self, work_id: str) -> dict[str, Any]:
        return self.client.get(f"/api/v1/work/{work_id}").get_json()

    def get_work_events(
        self, _work_id: str, *, after: int = 0, limit: int, newest: bool = False
    ) -> dict[str, Any]:
        return self.events(after=after, limit=limit, **({"tail": limit} if newest else {}))


@pytest.fixture
def failed(tmp_path: Any) -> Iterator[Failed]:
    prepare_web_test_data_root(tmp_path)
    tokens = BootstrapTokenStore()
    app = create_app(data_root=str(tmp_path), testing=True, bootstrap_tokens=tokens)
    actor = current_execution_actor.set(HostActor("pandrator-cli"))
    try:
        yield Failed(app, tokens.issue())
    finally:
        current_execution_actor.reset(actor)
        app.extensions["pandrator"]["database"].dispose()


def test_the_newest_lines_come_in_their_order(failed: Failed) -> None:
    everything = failed.events(limit=500)["items"]
    newest = failed.events(tail=10)
    assert newest["items"] == everything[-10:]
    assert newest["next_cursor"] == everything[-1]["id"]
    assert failed.events(tail=10, after=everything[-4]["id"])["items"] == everything[-3:]
    assert failed.events(tail=10, after=everything[-1]["id"])["items"] == []


def test_a_traceback_is_kept_once_with_the_failure(failed: Failed) -> None:
    traced = [
        event
        for event in failed.queue.events_for(failed.id)
        if "Traceback (most recent call last)" in json.dumps(event.payload_json)
    ]
    assert [event.event_type for event in traced] == ["job.failed"]
    assert any(
        "failed: The speech service does not answer." in str(event.payload_json.get("message"))
        for event in failed.queue.events_for(failed.id)
        if event.event_type == "job.log"
    )


def test_an_assistant_reads_the_end_of_the_log(failed: Failed) -> None:
    runtime: Any = SimpleNamespace(require_application=lambda: failed)
    result = get_work(runtime, GetWorkInput(work_id=failed.id, include_events=True)).result
    lines = result["events"]["items"]
    assert len(lines) == 50
    assert lines[-1]["event"] == "job.failed"
    assert lines[-1]["message"] == "The speech service does not answer."
    assert any(line.get("message") == "Passage 119 of 120 is spoken." for line in lines)
    assert result["events"]["tracebacks_left_out"] == 1
    # About 2,000 tokens.
    assert len(json.dumps(result)) < 8_000
    assert "Traceback" not in json.dumps(result)

    log = get_work(runtime, GetWorkInput(work_id=failed.id, events_after=0, event_limit=20)).result[
        "events"
    ]
    assert len(log["items"]) == 20
    assert log["next_cursor"] == failed.events(limit=20)["items"][-1]["id"]
    rest = get_work(
        runtime,
        GetWorkInput(
            work_id=failed.id,
            events_after=log["next_cursor"],
            event_limit=200,
            full_events=True,
        ),
    ).result["events"]
    assert "Traceback (most recent call last)" in rest["items"][-1]["data"]["trace"]
