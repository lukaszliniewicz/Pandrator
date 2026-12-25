from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from pandrator_mcp.errors import PandratorMcpError
from pandrator_mcp.schemas import GetWorkInput
from pandrator_mcp.tools.e2e import _safe_tts_service
from pandrator_mcp.tools.work import get_work
from pandrator_mcp.work_mapping import manager_task_log, manager_work_projection


def test_success_inspects_catalogue_passively_and_distinguishes_loaded_from_selectable():
    service = {
        "id": "audio_cpp",
        "available": True,
        "models": ["base", "design"],
        "model_catalog": [
            {"id": "base", "loaded": True},
            {"id": "design", "loaded": False},
            {"id": "uninstalled"},
        ],
    }
    application = Mock()
    application.tts_catalog.return_value = {"services": [service]}
    runtime = SimpleNamespace(
        application=application, require_application=lambda: application, manager=Mock()
    )
    runtime.manager.operation.return_value = {"id": "operation", "state": "succeeded"}
    result = get_work(runtime, GetWorkInput(work_type="manager_operation", work_id="operation"))
    assert result.work.state == "succeeded"
    application.tts_catalog.assert_called_once_with(refresh=False)
    assert result.result["tts_catalogue_refresh"]["status"] == "inspected"
    states = result.result["tts_catalogue_refresh"]["services"][0]["model_states"]
    assert states == [
        {
            "id": "base",
            "listed": True,
            "selectable": True,
            "selectability_reason": "available",
            "loaded": True,
        },
        {
            "id": "design",
            "listed": True,
            "selectable": True,
            "selectability_reason": "available",
            "loaded": False,
        },
        {
            "id": "uninstalled",
            "listed": False,
            "selectable": False,
            "selectability_reason": "not_advertised",
            "loaded": None,
        },
    ]
    assert _safe_tts_service(service, model_ids=["design"])["model_states"] == [states[1]]


@pytest.mark.parametrize(
    ("message", "shown"),
    [
        (
            r"Kokoro stopped (exit code 3). See D:\Installed Programs\New folder\Pandrator\logs\kokoro.log.",
            "Kokoro stopped (exit code 3). See kokoro.log.",
        ),
        (r"No access to \\nas\media\book.wav", "No access to book.wav"),
        # A failed command as Python words it.
        (
            f"Command {[chr(92).join(('D:', 'New folder', 'Pandrator', 'pixi.exe')), 'run']} returned 1.",
            "Command ['pixi.exe', 'run'] returned 1.",
        ),
        (
            f"Command {[chr(92) * 2 + chr(92).join(('nas', 'jan', 'pixi.exe'))]} returned 1.",
            "Command ['pixi.exe'] returned 1.",
        ),
        ("See /home/jan kowalski/Pandrator/logs/kokoro.log.", "See kokoro.log."),
        ("Not found: C:/Users/jan/x.txt", "Not found: x.txt"),
        ("Fetching https://pypi.org/simple/x failed, and/or timed out.", None),
        ("Kokoro / audio.cpp needs 3/4 of 16:9", None),
    ],
)
def test_a_manager_message_names_files_without_their_folders(message, shown):
    expected = shown or message
    operation = {
        "id": "operation",
        "state": "failed",
        "error_message": message,
        "recovery": {"left_out": {"kokoro": {"message": message}}},
    }
    projected = manager_work_projection(operation)
    assert projected["error"]["message"] == expected
    assert projected["left_out"][0]["reason"] == expected
    log = manager_task_log({"items": [{"task": {}, "error": {"message": message}}]})
    assert log["items"][0]["error"]["message"] == expected


def test_an_installation_without_a_failed_extra_says_what_is_missing():
    runtime = SimpleNamespace(
        application=None, require_application=Mock(), manager=Mock()
    )
    runtime.manager.operation.return_value = {
        "id": "operation",
        "state": "succeeded",
        "recovery": {
            "private": "C:/secret",
            "left_out": {"kokoro": {"message": "nmake was not found", "trace": "C:/secret"}},
        },
    }
    outcome = get_work(
        runtime, GetWorkInput(work_type="manager_operation", work_id="operation")
    )
    assert outcome.work.detail == "Not installed: kokoro"
    assert outcome.result["left_out"] == [
        {"component_id": "kokoro", "reason": "nmake was not found"}
    ]
    assert "secret" not in str(outcome.result)


def test_restart_during_catalogue_inspection_does_not_hide_completed_operation():
    application = Mock()
    application.tts_catalog.side_effect = PandratorMcpError("application_unavailable", "Restarting")
    runtime = SimpleNamespace(
        application=application, require_application=lambda: application, manager=Mock()
    )
    runtime.manager.operation.return_value = {"id": "operation", "state": "succeeded"}
    result = get_work(runtime, GetWorkInput(work_type="manager_operation", work_id="operation"))
    application.tts_catalog.assert_called_once_with(refresh=False)
    assert result.work.state == "succeeded"
    assert result.result["tts_catalogue_refresh"]["status"] == "application_unavailable"
    assert result.result["tts_catalogue_refresh"]["retry_tool"] == "pandrator_get_tts_catalog"
