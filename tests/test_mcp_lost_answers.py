"""When an answer is lost, the assistant still learns whether the work was done."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest
import requests

from pandrator_mcp.clients.application import ApplicationClient
from pandrator_mcp.clients.manager_proxy import ApplicationProxyManagerGateway
from pandrator_mcp.clients.manager_recovery import RecoveryManagerGateway
from pandrator_mcp.credentials import CredentialResolver
from pandrator_mcp.errors import PandratorMcpError
from pandrator_mcp.results import ToolOutcome
from pandrator_mcp.schemas import (
    ClaimMediaEditDispatchBatchInput,
    ControlRuntimeInput,
    RenewMediaEditDispatchBatchInput,
)
from pandrator_mcp.tools.manager import control_runtime
from pandrator_mcp.tools.media_edit_dispatch import (
    claim_media_edit_dispatch_batch,
    renew_media_edit_dispatch_batch,
)
from tests.test_mcp_application_client import (
    FakeResponse,
    MemoryCredentialBackend,
    RecoveryManagerGatewayTests,
    local_registry,
)

NO_ANSWER = PandratorMcpError("application_unavailable", "Away.", retryable=True)
GONE = PandratorMcpError("not_found", "No such job.")


class Session(requests.Session):
    """Answers each request with the next of ``answers``."""

    def __init__(self, *answers: Any) -> None:
        super().__init__()
        self.answers = list(answers)
        self.calls: list[tuple[str, str, float]] = []

    def request(self, method: str, url: str, **options: Any) -> Any:  # type: ignore[override]
        self.calls.append((method, url, options["timeout"]))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def get(self, url: str, **options: Any) -> Any:  # type: ignore[override]
        return self.request("GET", url, **options)


def client(*answers: Any) -> tuple[ApplicationClient, Session]:
    session = Session(*answers)
    return ApplicationClient(
        local_registry("http://127.0.0.1:8097").bind("local"),
        CredentialResolver(()),
        session=session,
        local_bootstrap=lambda *_: "csrf",
    ), session


@pytest.fixture
def no_pauses(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    pauses: list[float] = []
    monkeypatch.setattr(time, "sleep", pauses.append)
    return pauses


def test_one_unanswered_question_does_not_lose_the_job(no_pauses: list[float]) -> None:
    application, _ = client()
    running, done = {"id": "job", "state": "running"}, {"id": "job", "state": "succeeded"}
    with mock.patch.object(
        application, "get_work", side_effect=[NO_ANSWER, running, NO_ANSWER, done]
    ):
        assert application.wait_for_job("job", timeout_seconds=30) == done
    with (
        mock.patch.object(application, "get_work", side_effect=[running, *[NO_ANSWER] * 40]),
        mock.patch("time.monotonic", side_effect=[float(tick) for tick in range(200)]),
    ):
        assert application.wait_for_job("job", timeout_seconds=20) == running
    with mock.patch.object(application, "get_work", side_effect=[running, GONE]):
        with pytest.raises(PandratorMcpError) as gone:
            application.wait_for_job("job", timeout_seconds=30)
    assert gone.value.code == "not_found"
    with mock.patch.object(application, "get_work", side_effect=NO_ANSWER):
        with pytest.raises(PandratorMcpError):
            application.wait_for_job("job", timeout_seconds=0)


def test_a_preview_that_takes_long_changed_nothing() -> None:
    late = [requests.exceptions.ReadTimeout() for _ in range(4)]
    application, session = client(*late)
    for preview in (
        lambda: application.preview_speech_segment("project", revision_id="r", segment_id="s"),
        lambda: application.preview_speech_selection_batch("project", body={}),
        lambda: application.get_speech_selection_context("project", body={}),
        lambda: application.inspect_dispatch_split_boundaries("batch", lease_token="t", cue_id=1),
    ):
        with pytest.raises(PandratorMcpError) as refused:
            preview()
        assert refused.value.details["operation_outcome"] == "not_applicable"
        assert refused.value.details["retry_policy"] == "safe_to_retry_read"
        assert session.calls[-1][2] == 45


def test_an_answer_that_is_too_large_tells_its_status() -> None:
    application, _ = client(FakeResponse(201, body=b"x" * (9 * 1024 * 1024)))
    with pytest.raises(PandratorMcpError) as refused:
        application._request_json("/api/v1/projects", method="POST", body={})
    assert refused.value.code == "response_too_large"
    assert refused.value.details == {"status": 201}


def recovery(*answers: Any) -> tuple[RecoveryManagerGateway, Session]:
    session = Session(*answers)
    secrets = MemoryCredentialBackend({"manager/recovery": "secret"})
    return RecoveryManagerGateway(
        RecoveryManagerGatewayTests.binding(), CredentialResolver((secrets,)), session=session
    ), session


def start(manager: Any) -> dict[str, Any] | ToolOutcome:
    return control_runtime(
        SimpleNamespace(manager=manager),  # type: ignore[arg-type]
        ControlRuntimeInput(
            action="start",
            runtime_target="managed_services",
            service_ids=("tts.audio_cpp",),
            idempotency_key="start-sound:1",
            confirmation="runtime-control",
        ),
    )


@pytest.mark.parametrize("way", ["through Pandrator", "directly"])
def test_a_service_that_starts_slowly_is_still_starting(way: str, no_pauses: list[float]) -> None:
    late = requests.exceptions.ReadTimeout()
    if way == "directly":
        manager, session = recovery(late)
    else:
        application, session = client(late)
        manager = ApplicationProxyManagerGateway(application)
    outcome = start(manager)
    assert isinstance(outcome, ToolOutcome)
    assert outcome.result["state"] == "unconfirmed"
    assert [action.tool for action in outcome.next_actions] == ["pandrator_manager_status"]
    # Only the Manager knows the key, so Pandrator is not asked about it.
    assert [call[0] for call in session.calls] == ["POST"]
    assert session.calls[0][2] == 45
    assert no_pauses == []


def test_a_manager_that_is_away_is_not_a_slow_one() -> None:
    manager, _ = recovery(requests.exceptions.ConnectTimeout())
    with pytest.raises(PandratorMcpError) as refused:
        start(manager)
    assert refused.value.code == "manager_unavailable"


def test_the_doctor_has_two_minutes() -> None:
    late = requests.exceptions.ReadTimeout()
    direct, session = recovery(late)
    with pytest.raises(PandratorMcpError) as refused:
        direct.doctor()
    assert refused.value.code == "manager_response_timeout"
    assert refused.value.details["retry_policy"] == "safe_to_retry_read"
    application, proxied = client(late)
    with pytest.raises(PandratorMcpError):
        application.manager_read("doctor")
    assert session.calls[0][2] == proxied.calls[0][2] == 120


def test_each_renewal_of_a_lease_is_a_request_of_its_own() -> None:
    ends = iter(["12:15", "12:30", "12:45", "13:00"])
    application = mock.Mock()
    application.claim_media_edit_dispatch_batch.side_effect = lambda *_, **__: {
        "batch_id": "batch",
        "lease_token": next(tokens),
        "lease_expires_at": next(ends),
    }
    application.renew_media_edit_dispatch_batch.side_effect = lambda *_, **__: {
        "batch_id": "batch",
        "lease_expires_at": next(ends),
    }
    tokens = iter(["first-lease-token", "second-lease-token"])
    runtime: Any = SimpleNamespace(require_application=lambda: application)

    def claim() -> ToolOutcome:
        return claim_media_edit_dispatch_batch(
            runtime,
            ClaimMediaEditDispatchBatchInput(run_id="run", idempotency_key="claim-run:1"),
        )

    keys = []
    outcome = claim()
    releases = [outcome.next_actions[1].arguments["idempotency_key"]]
    for _ in range(2):
        renew = outcome.next_actions[0]
        assert renew.tool == "pandrator_update_dispatch_lease"
        assert (renew.arguments["action"], renew.arguments["kind"]) == ("renew", "media_edit")
        keys.append(renew.arguments["idempotency_key"])
        outcome = renew_media_edit_dispatch_batch(
            runtime,
            RenewMediaEditDispatchBatchInput.model_validate(
                {
                    key: value
                    for key, value in renew.arguments.items()
                    if key in RenewMediaEditDispatchBatchInput.model_fields
                }
            ),
        )
    keys.append(outcome.next_actions[0].arguments["idempotency_key"])
    outcome = claim()
    keys.append(outcome.next_actions[0].arguments["idempotency_key"])
    releases.append(outcome.next_actions[1].arguments["idempotency_key"])
    assert len(set(keys)) == 4
    assert len(set(releases)) == 2
    # The lease is a secret of the one who holds it.
    assert not any("lease-token" in key for key in keys + releases)
