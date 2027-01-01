"""A refusal reaches the assistant with its reason."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from typing import Any, get_args

import pytest
import requests

from pandrator_mcp.clients import application
from pandrator_mcp.clients.application import ApplicationClient
from pandrator_mcp.clients.manager_recovery import _raise_for_recovery_response
from pandrator_mcp.credentials import CredentialResolver
from pandrator_mcp.errors import FailureCode, PandratorMcpError
from pandrator_mcp.refusals import OPAQUE_CONFLICT_CODES
from tests import test_mcp_application_client as transport

WEB = Path(__file__).resolve().parents[1] / "pandrator" / "web"
HOST_PATH = re.compile(r"(?<![\w.])/(?:home|var|usr|tmp|etc|opt|srv|Users)/|\b[A-Za-z]:\\")


def _literal(node: ast.expr | None) -> Any:
    return node.value if isinstance(node, ast.Constant) else None


def _server_refusals() -> list[tuple[str, int, str]]:
    """Every literal code, status and message the server refuses with."""

    found = []
    for source in sorted(WEB.rglob("*.py")):
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if not (name in {"error_response", "_error"} or name.endswith("Error")):
                continue
            values = [_literal(argument) for argument in node.args]
            keywords = {item.arg: _literal(item.value) for item in node.keywords}
            code = keywords.get("code") or (values[0] if values else None)
            if not isinstance(code, str) or not re.fullmatch(r"[a-z]+(_[a-z]+)+", code):
                continue
            status = next(
                (
                    value
                    for value in [keywords.get("status"), keywords.get("status_code"), *values]
                    if type(value) is int and 400 <= value < 600
                ),
                None,
            )
            if status is None:
                continue
            message = values[1] if len(values) > 1 and isinstance(values[1], str) else ""
            found.append((code, status, message))
    return found


def _refused(status: int, code: str, message: str, details: Any = None) -> PandratorMcpError:
    payload = {"error": {"code": code, "message": message, "details": details}}
    with pytest.raises(PandratorMcpError) as caught:
        application._raise_for_response(status, payload, "inspect_state", {})
    return caught.value


def test_every_refusal_of_the_server_arrives_or_is_opaque_on_purpose() -> None:
    refusals = [
        entry
        for entry in _server_refusals()
        if (entry[1] < 500 or entry[1] == 503) and entry[1] != 401
    ]
    assert len(refusals) > 150
    reason = "The reason in the server's words."
    for code, status, _message in refusals:
        error = _refused(status, code, reason)
        if code == "route_not_found":
            # Said in words of its own: the application is older than the tool.
            assert error.code == "incompatible_downstream"
            continue
        assert code in {error.code, error.details.get("downstream_code")} or code == "starting"
        if code == "starting":
            continue
        if status == 409 and code in OPAQUE_CONFLICT_CODES:
            assert reason not in str(error)
        else:
            assert str(error) == reason, (status, code)
        if status == 409:
            assert error.code != "revision_conflict" or "revision" in code


def test_no_written_refusal_of_the_server_names_a_path_of_the_computer() -> None:
    assert [entry for entry in _server_refusals() if HOST_PATH.search(entry[2])] == []


def test_every_code_passed_on_as_it_is_can_be_reported() -> None:
    assert application._PASSTHROUGH_ERROR_CODES <= set(get_args(FailureCode))


def test_field_errors_are_kept_without_what_was_sent() -> None:
    error = _refused(
        422,
        "validation_error",
        "The request payload is invalid.",
        [{"loc": ["updates", 0, "text"], "msg": "String too long", "input": "x" * 9000}],
    )
    assert error.details["errors"] == [{"loc": ["updates", 0, "text"], "msg": "String too long"}]


def test_addresses_inside_the_hosts_network_are_taken_out() -> None:
    error = _refused(
        422,
        "provider_test_failed",
        "No answer from http://127.0.0.1:8020/v1 or 192.168.1.7:9000 or http://xtts:80; "
        "see https://example.org/help." + "x" * 3000,
        {"url": "http://10.0.0.4/x", "api_token": "abc"},
    )
    text = str(error) + json.dumps(error.details)
    for private in ("127.0.0.1", "192.168.1.7", "//xtts", "10.0.0.4", "abc"):
        assert private not in text
    assert "https://example.org/help" in str(error)
    assert len(str(error)) <= 2000


def _client(session: requests.Session) -> ApplicationClient:
    return ApplicationClient(
        transport.local_registry("http://127.0.0.1:8097").bind("local"),
        CredentialResolver(()),
        session=session,
        local_bootstrap=lambda _target, _session: "csrf-value",
    )


def _envelope(status: int, code: str, message: str, details: Any = None):
    return transport.FakeResponse(
        status, {"error": {"code": code, "message": message, "details": details}}
    )


def test_a_service_that_did_not_start_says_why_and_what_was_left_stopped() -> None:
    client = _client(
        transport.FakeSession(
            [
                _envelope(
                    409,
                    "runtime_action_failed",
                    "XTTS exited with code 1 while starting.",
                    {"service_id": "xtts", "left_stopped": ["rvc"]},
                )
            ]
        )
    )
    with pytest.raises(PandratorMcpError) as caught:
        client.manager_runtime(
            action="start", service_ids=("xtts",), idempotency_key="start:xtts:0001"
        )
    assert caught.value.code == "state_conflict"
    assert str(caught.value) == "XTTS exited with code 1 while starting."
    assert caught.value.details["downstream_code"] == "runtime_action_failed"
    assert caught.value.details["left_stopped"] == ["rvc"]


def test_evidence_still_being_made_says_to_wait() -> None:
    reason = "Cited evidence is still running. Wait with pandrator_get_subtitle_evidence."
    client = _client(transport.FakeSession([_envelope(409, "evidence_pending", reason)]))
    with pytest.raises(PandratorMcpError) as caught:
        client._request_json("/api/v1/dispatch-runs/run/batches", method="POST", body={})
    assert (caught.value.code, str(caught.value)) == ("state_conflict", reason)


@pytest.mark.parametrize("status", [502, 503, 504])
def test_a_proxys_page_is_judged_by_its_status(status: int) -> None:
    page = transport.FakeResponse(status, body=b"<html>Bad gateway</html>")
    with pytest.raises(PandratorMcpError) as caught:
        _client(transport.FakeSession([page]))._request_json("/api/v1/sessions")
    assert caught.value.code == "downstream_unavailable"
    assert caught.value.details["status"] == status
    assert caught.value.details["retry_policy"] == "safe_to_retry_read"
    assert caught.value.retryable


def test_a_proxys_page_after_a_keyed_write_is_looked_up() -> None:
    class Proxy(transport.LostAnswerSession):
        def request(self, method: str, url: str, **kwargs: Any):
            self.writes.append({"url": url, **kwargs})
            if len(self.writes) == 1:
                return transport.FakeResponse(504, body=b"<html>timeout</html>")
            return self.replays.pop(0)

    session = Proxy(
        requests.exceptions.Timeout("unused"),
        [transport.lookup_answer("completed")],
        [transport.FakeResponse(200, {"cancelled": True})],
    )
    answer = _client(session)._request_json(
        "/api/v1/jobs/job/cancel", method="POST", body={}, idempotency_key="cancel:job:0001"
    )
    assert answer == {"cancelled": True}
    assert len(session.writes) == 2


@pytest.mark.parametrize(
    ("status", "code", "expected"),
    [
        (409, "idempotency_conflict", "idempotency_conflict"),
        (422, "invalid_audio", "validation_error"),
        (422, "invalid_chunk", "invalid_chunk"),
    ],
)
def test_an_upload_is_refused_like_any_other_write(status: int, code: str, expected: str) -> None:
    class Upload(transport.FakeSession):
        def put(self, url: str, **kwargs: Any):
            return self.request("PUT", url, **kwargs)

    client = _client(Upload([_envelope(status, code, "Check the format and try again.")]))
    with pytest.raises(PandratorMcpError) as caught:
        client._request_binary_json(
            "/api/v1/audio-imports/one",
            method="PUT",
            body=b"x",
            content_type="audio/wav",
            extra_headers={"Idempotency-Key": "audio:import:0001"},
        )
    assert caught.value.code == expected
    assert str(caught.value) == "Check the format and try again."


def test_a_recovery_refusal_keeps_its_reason_and_is_not_a_changed_revision() -> None:
    def refused(status: int, code: str) -> PandratorMcpError:
        with pytest.raises(PandratorMcpError) as caught:
            _raise_for_recovery_response(
                status,
                {"error": {"code": code, "message": "Why.", "details": {"missing": ["gpu"]}}},
            )
        return caught.value

    busy = refused(409, "maintenance_in_progress")
    assert (busy.code, str(busy)) == ("state_conflict", "Why.")
    assert busy.details["missing"] == ["gpu"]
    assert refused(409, "revision_conflict").code == "revision_conflict"
    assert str(refused(403, "forbidden")) == "Why."
    assert str(refused(503, "starting")) == "Why."
