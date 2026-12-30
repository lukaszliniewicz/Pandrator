"""Client response ownership uses native Requests responses without networking."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest
import requests
from pydantic import ValidationError

from pandrator_manager import client as client_module
from pandrator_manager.client import (
    ManagerApiError,
    ManagerClient,
    ManagerUnavailable,
    read_answer,
)
from pandrator_manager.context import WorkspaceLayout
from pandrator_manager.desktop import HOST_TEMP_MARKER, host_process_environment
from pandrator_manager.environments.temporary import platform_temp_variables
from pandrator_manager.models import (
    ConnectionDescriptor,
    DoctorReport,
)

# TMPDIR, or TMP and TEMP on Windows.
TEMP_VARIABLES = platform_temp_variables()


class ResponseSpy(requests.Response):
    def __init__(
        self,
        body: bytes = b"unconsumed stream",
        *,
        status_code: int = 200,
        instance: str = "fixture-instance",
    ) -> None:
        super().__init__()
        self.close_attempts = 0
        self.status_code = status_code
        self.headers["X-Pandrator-Manager-Instance"] = instance
        self.encoding = "utf-8"
        self.raw = io.BytesIO(body)

    def close(self) -> None:
        self.close_attempts += 1
        super().close()


@pytest.fixture
def transport(tmp_path: Path):
    layout = WorkspaceLayout.from_value(tmp_path)
    descriptor = ConnectionDescriptor(
        manager_version="fixture",
        workspace=str(layout.workspace),
        base_url="http://127.0.0.1:12345",
        instance_id="fixture-instance",
        pid=12345,
        process_create_time=1.0,
        executable="fixture-python",
    )
    session = requests.Session()
    try:
        yield ManagerClient(layout, descriptor, "fixture-secret", session=session), session
    finally:
        session.close()


def test_rejected_identity_closes_unconsumed_stream(transport):
    client, session = transport
    response = ResponseSpy(instance="another-instance")
    with mock.patch.object(session, "request", return_value=response):
        with pytest.raises(ManagerUnavailable, match="identity does not match"):
            client.request("GET", "/v1/activity", stream=True)
    assert response.close_attempts == 1
    assert response.raw.closed
    assert not response._content_consumed


def test_successful_stream_is_returned_unchanged_and_caller_owned(transport):
    client, session = transport
    response = ResponseSpy()
    with mock.patch.object(session, "request", return_value=response):
        returned = client.request("GET", "/v1/activity", stream=True)
    assert returned is response
    assert response.close_attempts == 0
    assert not response.raw.closed
    assert not response._content_consumed
    returned.close()
    assert response.close_attempts == 1
    assert response.raw.closed


def test_http_json_error_preserves_payload_status_and_message(transport):
    client, session = transport
    response = ResponseSpy(
        b'{"error":{"code":"fixture","message":"primary API failure"}}', status_code=409
    )
    with mock.patch.object(session, "request", return_value=response):
        with pytest.raises(ManagerApiError) as raised:
            client.request("POST", "/v1/plans", json_payload={}, stream=True)
    assert raised.value.status_code == 409
    assert raised.value.payload == {"error": {"code": "fixture", "message": "primary API failure"}}
    assert str(raised.value) == "primary API failure"
    assert response.close_attempts == 1


def test_http_invalid_json_keeps_truncated_text_fallback(transport):
    client, session = transport
    response = ResponseSpy(b"x" * 1100, status_code=503)
    with mock.patch.object(session, "request", return_value=response):
        with pytest.raises(ManagerApiError) as raised:
            client.request("GET", "/v1/status", stream=True)
    assert raised.value.status_code == 503
    assert raised.value.payload == {"error": {"message": "x" * 1000}}
    assert str(raised.value) == "x" * 1000
    assert response.close_attempts == 1


@pytest.mark.parametrize(
    "primary", [RuntimeError("decode failed"), KeyboardInterrupt("interrupted")]
)
def test_unexpected_decode_exception_is_preserved_and_response_closed(transport, primary):
    client, session = transport
    response = ResponseSpy(status_code=500)
    with (
        mock.patch.object(session, "request", return_value=response),
        mock.patch.object(response, "json", side_effect=primary),
        pytest.raises(type(primary)) as raised,
    ):
        client.request("GET", "/v1/status", stream=True)
    assert raised.value is primary
    assert response.close_attempts == 1
    assert response.raw.closed


def test_failure_construction_exception_is_preserved_and_response_closed(transport):
    client, session = transport
    response = ResponseSpy(b'{"error":{"message":"API failure"}}', status_code=500)
    primary = RuntimeError("error construction failed")
    with (
        mock.patch.object(session, "request", return_value=response),
        mock.patch.object(client_module, "ManagerApiError", side_effect=primary),
        pytest.raises(RuntimeError) as raised,
    ):
        client.request("GET", "/v1/status")
    assert raised.value is primary
    assert response.close_attempts == 1


def test_request_level_failure_has_no_response_cleanup(transport):
    client, session = transport
    unused = ResponseSpy()
    primary = requests.ConnectionError("request never returned")
    try:
        with (
            mock.patch.object(session, "request", side_effect=primary),
            pytest.raises(requests.ConnectionError) as raised,
        ):
            client.request("GET", "/v1/status", stream=True)
        assert raised.value is primary
        assert unused.close_attempts == 0
    finally:
        unused.close()


def test_ordinary_close_error_does_not_replace_primary_mismatch(transport):
    client, session = transport
    response = ResponseSpy(instance="another-instance")

    def failing_close():
        response.close_attempts += 1
        raise OSError("cleanup failed")

    try:
        with (
            mock.patch.object(session, "request", return_value=response),
            mock.patch.object(response, "close", side_effect=failing_close),
            pytest.raises(ManagerUnavailable) as raised,
        ):
            client.request("GET", "/v1/activity", stream=True)
        assert str(raised.value) == "Manager response identity does not match its descriptor."
        assert response.close_attempts == 1
    finally:
        response.raw.close()


@pytest.mark.parametrize("timeout", [(3.0, 5.0), None])
def test_explicit_timeout_is_forwarded_unchanged(transport, timeout):
    client, session = transport
    response = ResponseSpy()
    try:
        with mock.patch.object(session, "request", return_value=response) as request:
            client.request("GET", "/v1/status", timeout=timeout)
        assert request.call_args.kwargs["timeout"] is timeout
    finally:
        response.close()


def test_default_timeout_auth_and_idempotency_are_preserved(transport):
    client, session = transport
    response = ResponseSpy()
    payload = {"fixture": True}
    try:
        with mock.patch.object(session, "request", return_value=response) as request:
            client.request("POST", "/v1/plans", json_payload=payload, idempotency_key="fixture-key")
        assert request.call_args.args == ("POST", "http://127.0.0.1:12345/v1/plans")
        assert request.call_args.kwargs == {
            "headers": {
                "Authorization": "Bearer fixture-secret",
                "Accept": "application/json",
                "Idempotency-Key": "fixture-key",
            },
            "json": payload,
            "timeout": 30,
            "stream": False,
        }
        assert response.close_attempts == 0
    finally:
        response.close()


def test_recovery_page_ready_checks_the_page_and_its_identity(transport):
    client, session = transport
    good = ResponseSpy(b"<html>Pandrator</html>", status_code=200)
    good.headers["Content-Type"] = "text/html; charset=utf-8"
    with mock.patch.object(session, "get", return_value=good) as get:
        assert client.recovery_page_ready() is True
    get.assert_called_once()
    assert good.close_attempts == 1

    missing = ResponseSpy(b'{"error": "not found"}', status_code=404)
    missing.headers["Content-Type"] = "application/json"
    with mock.patch.object(session, "get", return_value=missing):
        assert client.recovery_page_ready() is False
    assert missing.close_attempts == 1

    wrong = ResponseSpy(b"<html></html>", status_code=200, instance="other")
    wrong.headers["Content-Type"] = "text/html"
    with mock.patch.object(session, "get", return_value=wrong):
        with pytest.raises(ManagerUnavailable, match="identity"):
            client.recovery_page_ready()

    with mock.patch.object(
        session,
        "get",
        side_effect=requests.Timeout("busy computer"),
    ):
        assert client.recovery_page_ready() is True


def test_ensure_running_does_not_reuse_a_manager_without_its_page(tmp_path):
    broken = mock.Mock()
    broken.status.return_value = {"ready": True}
    broken.recovery_page_ready.return_value = False
    broken.request.return_value.json.return_value = {"items": []}
    fresh = mock.Mock()
    fresh.status.return_value = {"ready": True}
    fresh.recovery_page_ready.return_value = True
    discovered = iter([broken, fresh])
    with (
        mock.patch.object(
            ManagerClient,
            "discover",
            side_effect=lambda _workspace: next(discovered),
        ),
        mock.patch.object(ManagerClient, "start_daemon") as start,
    ):
        selected = ManagerClient.ensure_running(tmp_path, timeout_seconds=1)
    assert selected is fresh
    broken._stop_when_idle.assert_called_once_with()
    start.assert_called_once_with(tmp_path)


def test_ensure_running_keeps_a_manager_that_is_working_without_its_page(tmp_path):
    broken = mock.Mock()
    broken.status.return_value = {"ready": True}
    broken.recovery_page_ready.return_value = False
    broken.request.return_value.json.return_value = {
        "items": [{"state": "running"}]
    }
    with (
        mock.patch.object(ManagerClient, "discover", return_value=broken),
        mock.patch.object(ManagerClient, "start_daemon") as start,
    ):
        selected = ManagerClient.ensure_running(tmp_path, timeout_seconds=1)
    assert selected is broken
    broken._stop_when_idle.assert_not_called()
    start.assert_not_called()


def test_ensure_running_keeps_a_manager_that_has_just_begun_something(tmp_path):
    broken = mock.Mock()
    broken.status.return_value = {"ready": True}
    broken.recovery_page_ready.return_value = False
    broken.request.return_value.json.return_value = {"items": []}
    broken._stop_when_idle.return_value = False
    with (
        mock.patch.object(ManagerClient, "discover", return_value=broken),
        mock.patch.object(ManagerClient, "start_daemon") as start,
    ):
        assert ManagerClient.ensure_running(tmp_path, timeout_seconds=1) is broken
    start.assert_not_called()


def test_only_an_idle_manager_is_stopped_for_its_page():
    client = ManagerClient.__new__(ManagerClient)
    with (
        mock.patch.object(ManagerClient, "stop_manager") as stop,
        mock.patch.object(
            ManagerClient, "_wait_for_shutdown_confirmation", return_value=True
        ) as wait,
    ):
        assert client._stop_when_idle() is True
        stop.assert_called_once_with(only_when_idle=True)
        wait.reset_mock()
        stop.side_effect = ManagerApiError(
            409, {"error": {"code": "maintenance_in_progress", "message": "busy"}}
        )
        assert client._stop_when_idle() is False
        wait.assert_not_called()


def test_windows_temp_variables_are_set_and_restored_together(tmp_path):
    from pandrator_manager.environments import temporary

    layout = WorkspaceLayout.from_value(tmp_path / "workspace")
    layout.state.mkdir(parents=True)
    assert temporary.platform_temp_variables("nt") == ("TMP", "TEMP")
    assert temporary.platform_temp_variables("posix") == ("TMPDIR",)
    with (
        mock.patch.object(sys, "frozen", True, create=True),
        mock.patch.object(
            temporary, "platform_temp_variables", return_value=("TMP", "TEMP")
        ),
    ):
        environment, folder = temporary.packaged_process_environment(
            layout,
            {
                "PATH": "/bin",
                "TMP": "C:\\old\\tmp",
                "TEMP": "C:\\old\\temp",
            },
        )
    assert folder is not None
    assert environment["TMP"] == str(folder)
    assert environment["TEMP"] == str(folder)
    assert json.loads(environment[HOST_TEMP_MARKER]) == {
        "TMP": "C:\\old\\tmp",
        "TEMP": "C:\\old\\temp",
    }
    restored = host_process_environment(environment)
    assert restored["TMP"] == "C:\\old\\tmp"
    assert restored["TEMP"] == "C:\\old\\temp"
    assert HOST_TEMP_MARKER not in restored

    with (
        mock.patch.object(sys, "frozen", True, create=True),
        mock.patch.object(
            temporary, "platform_temp_variables", return_value=("TMP", "TEMP")
        ),
    ):
        environment, folder = temporary.packaged_process_environment(
            layout,
            {"PATH": "/bin"},
        )
    assert folder is not None
    assert environment["TMP"] == str(folder)
    assert environment["TEMP"] == str(folder)
    assert json.loads(environment[HOST_TEMP_MARKER]) == {
        "TMP": None,
        "TEMP": None,
    }
    restored = host_process_environment(environment)
    assert "TMP" not in restored
    assert "TEMP" not in restored
    assert HOST_TEMP_MARKER not in restored

    with (
        mock.patch.object(sys, "frozen", True, create=True),
        mock.patch.object(
            temporary, "platform_temp_variables", return_value=("TMP", "TEMP")
        ),
    ):
        environment, folder = temporary.packaged_process_environment(
            layout,
            {"PATH": "/bin", "TMP": "C:\\old\\tmp"},
        )
    assert folder is not None
    assert json.loads(environment[HOST_TEMP_MARKER]) == {
        "TMP": "C:\\old\\tmp",
        "TEMP": None,
    }
    restored = host_process_environment(environment)
    assert restored["TMP"] == "C:\\old\\tmp"
    assert "TEMP" not in restored


def test_unset_tmpdir_is_removed_again_for_host_tools(tmp_path):
    from pandrator_manager.environments import temporary

    layout = WorkspaceLayout.from_value(tmp_path / "workspace")
    layout.state.mkdir(parents=True)
    with mock.patch.object(sys, "frozen", True, create=True):
        environment, folder = temporary.packaged_process_environment(
            layout,
            {"PATH": "/bin"},
        )
    assert folder is not None
    assert environment[TEMP_VARIABLES[0]] == str(folder)
    assert json.loads(environment[HOST_TEMP_MARKER]) == dict.fromkeys(TEMP_VARIABLES)
    restored = host_process_environment(environment)
    assert not set(TEMP_VARIABLES) & set(restored)


def test_packaged_start_gets_a_state_temp_folder_and_installation_cwd(tmp_path):
    workspace = tmp_path / "My Books"
    workspace.mkdir()
    layout = WorkspaceLayout.from_value(workspace)
    fake_process = mock.Mock(pid=9999999)
    with (
        mock.patch.object(client_module, "active_manager_bundle", return_value=None),
        mock.patch.object(client_module, "installed_launcher", return_value=None),
        mock.patch.object(client_module, "pending_handoffs", return_value=()),
        mock.patch.object(client_module, "pending_uninstalls", return_value=()),
        mock.patch.object(sys, "frozen", True, create=True),
        mock.patch.object(
            client_module,
            "host_process_environment",
            return_value={"PATH": "/bin", **dict.fromkeys(TEMP_VARIABLES, "/host/tmp")},
        ),
        mock.patch.object(
            client_module.subprocess,
            "Popen",
            return_value=fake_process,
        ) as popen,
        mock.patch.object(client_module.threading, "Thread"),
    ):
        assert ManagerClient.start_daemon(workspace) is fake_process
    kwargs = popen.call_args.kwargs
    assert kwargs["cwd"] == str(layout.root)
    environment = kwargs["env"]
    folder = Path(environment[TEMP_VARIABLES[0]])
    assert folder.is_relative_to(layout.state / "temp")
    assert folder.is_dir()
    assert HOST_TEMP_MARKER in environment
    restored = host_process_environment(environment)
    assert restored[TEMP_VARIABLES[0]] == "/host/tmp"
    assert HOST_TEMP_MARKER not in restored


def test_temp_folders_of_dead_processes_are_cleared_and_live_ones_stay(tmp_path):
    from pandrator_manager.environments import temporary

    layout = WorkspaceLayout.from_value(tmp_path / "workspace")
    layout.state.mkdir(parents=True)
    base = {"PATH": os.environ.get("PATH", ""), **dict.fromkeys(TEMP_VARIABLES, "/host/tmp")}
    live = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    settled = mock.patch.object(temporary, "_SETTLED_SECONDS", 0)
    settled.start()
    try:
        with mock.patch.object(sys, "frozen", True, create=True):
            _environment, live_folder = temporary.packaged_process_environment(
                layout, base
            )
            assert live_folder is not None
            temporary.claim_process_temporary(live_folder, live)
            _environment, dead_folder = temporary.packaged_process_environment(
                layout, base
            )
        assert dead_folder is not None
        short = subprocess.Popen([sys.executable, "-c", "pass"])
        temporary.claim_process_temporary(dead_folder, short)
        short.wait()
        with mock.patch.object(sys, "frozen", True, create=True):
            _environment, new_folder = temporary.packaged_process_environment(
                layout, base
            )
        assert new_folder is not None
        assert live_folder.is_dir()
        assert not dead_folder.exists()
        assert new_folder.is_dir()
    finally:
        live.kill()
        live.wait()
        settled.stop()
    # A folder this young may belong to a program that is just starting.
    temporary.cleanup_process_temporaries(layout)
    assert live_folder.is_dir()
    # Windows can keep an ended process in its list for a moment.
    deadline = time.monotonic() + 30
    while live_folder.exists() and time.monotonic() < deadline:
        os.utime(live_folder, (0, 0))
        temporary.cleanup_process_temporaries(layout)
        time.sleep(0.1)
    assert not live_folder.exists()


def test_a_folder_in_use_stays_when_the_starter_ended_without_naming_the_owner(tmp_path):
    from pandrator_manager.environments import temporary

    layout = WorkspaceLayout.from_value(tmp_path / "workspace")
    folder = temporary.temporary_root(layout) / "process-orphan"
    unpacked = folder / "_MEI123"
    unpacked.mkdir(parents=True)
    temporary._write_identity(folder, 9999999, 1.0)
    os.utime(folder, (0, 0))
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)", str(unpacked)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        temporary.cleanup_process_temporaries(layout)
        assert unpacked.is_dir()
    finally:
        child.kill()
        child.wait()
    os.utime(folder, (0, 0))
    temporary.cleanup_process_temporaries(layout)
    assert not folder.exists()


def test_packaged_tray_start_gets_a_temp_folder_and_installation_cwd(tmp_path):
    from pandrator_manager import tray
    from pandrator_manager.environments.temporary import temporary_root

    layout = WorkspaceLayout.from_value(tmp_path / "workspace")
    layout.root.mkdir(parents=True)
    process = mock.Mock(pid=9999999)
    with (
        mock.patch.object(tray, "tray_available", return_value=(True, "")),
        mock.patch.object(tray, "_tray_command", return_value=("launcher", "tray")),
        mock.patch.object(
            tray,
            "host_process_environment",
            return_value={"PATH": "/bin", **dict.fromkeys(TEMP_VARIABLES, "/host/tmp")},
        ),
        mock.patch.object(tray.sys, "frozen", True, create=True),
        mock.patch.object(tray.sys, "platform", "linux"),
        mock.patch.object(tray.subprocess, "Popen", return_value=process) as launch,
        mock.patch.object(tray.threading, "Thread"),
    ):
        assert tray.launch_tray_background(layout) == (True, "")
    kwargs = launch.call_args.kwargs
    assert kwargs["cwd"] == str(layout.root)
    folder = Path(kwargs["env"][TEMP_VARIABLES[0]])
    assert folder.is_relative_to(temporary_root(layout))
    assert folder.is_dir()
    restored = host_process_environment(kwargs["env"])
    assert restored[TEMP_VARIABLES[0]] == "/host/tmp"


def test_a_client_reads_the_answer_of_a_newer_manager():
    check = {
        "id": "disk",
        "category": "workspace",
        "status": "pass",
        "message": "There is room.",
    }
    answer = {
        "healthy": True,
        "checks": [check, {**check, "advice": "new", "since": "0.99"}],
        "summary": {"pass": 2},
        "history": ["new"],
    }
    report = read_answer(DoctorReport, answer)
    assert [item.message for item in report.checks] == ["There is room."] * 2
    assert "history" in answer

    del answer["healthy"]
    with pytest.raises(ValidationError):
        read_answer(DoctorReport, answer)
