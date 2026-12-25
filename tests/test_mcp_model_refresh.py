from types import SimpleNamespace
from unittest.mock import Mock

from pandrator_mcp.errors import PandratorMcpError
from pandrator_mcp.schemas import GetWorkInput
from pandrator_mcp.tools.e2e import _safe_tts_service
from pandrator_mcp.tools.work import get_work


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
