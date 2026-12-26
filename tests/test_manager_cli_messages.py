"""What the command line says, and the names and models it accepts."""

import json
import os
import subprocess
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from pandrator_manager import cli
from pandrator_manager.client import ManagerApiError
from pandrator_manager.components.slots import component_container, component_pointer
from pandrator_manager.context import WorkspaceLayout
from pandrator_manager.models import OperationKind


def _run(arguments, client=None):
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        if client is None:
            code = cli.main(arguments)
        else:
            with mock.patch(
                "pandrator_manager.cli.ManagerClient.ensure_running", return_value=client
            ):
                code = cli.main(arguments)
    return code, output.getvalue(), errors.getvalue()


def _config(directory, client):
    return _run(
        ["--workspace", str(directory), "mcp-config", "codex", "--include-credential"], client
    )


def test_mcp_config_before_the_first_start_says_to_start_pandrator(tmp_path):
    layout = WorkspaceLayout.from_value(tmp_path)
    # Installed, but its Python environment is only made at the first start.
    slot = component_container(layout, "pandrator") / "versions" / "one"
    slot.mkdir(parents=True)
    pointer = component_pointer(layout, "pandrator")
    pointer.parent.mkdir(parents=True, exist_ok=True)
    pointer.write_text(json.dumps({"component_id": "pandrator", "path": str(slot)}))
    failed = subprocess.CompletedProcess((), 1, "", "ModuleNotFoundError: No module named 'mcp'")
    with mock.patch("pandrator_manager.cli.subprocess.run", return_value=failed):
        code, _, errors = _config(tmp_path, SimpleNamespace(layout=layout))
    assert code == 2
    assert "Start Pandrator once, then run this again." in errors
    assert "repair" not in errors


def test_mcp_config_of_a_broken_installation_shows_the_last_message(tmp_path):
    layout = WorkspaceLayout.from_value(tmp_path)
    name = "python.exe" if os.name == "nt" else "bin/python"
    python = tmp_path / "Pandrator" / ".pixi" / "envs" / "default" / name
    python.parent.mkdir(parents=True)
    python.write_text("")
    failed = subprocess.CompletedProcess((), 1, "", "Traceback\nOSError: disk is full\n")
    with (
        mock.patch("pandrator_manager.cli.runtime_python", return_value=python),
        mock.patch("pandrator_manager.cli.application_root", return_value=Path(tmp_path)),
        mock.patch("pandrator_manager.cli.subprocess.run", return_value=failed),
    ):
        code, _, errors = _config(tmp_path, SimpleNamespace(layout=layout))
    assert code == 2
    assert "repair or update the installation" in errors
    assert "OSError: disk is full" in errors


@pytest.mark.parametrize(
    "states,expected",
    [
        ({"pandrator.api": "healthy"}, "runtime-start pandrator.mcp"),
        ({}, "start Pandrator once"),
    ],
)
def test_mcp_paths_names_the_service_to_start(tmp_path, states, expected):
    client = SimpleNamespace(
        layout=WorkspaceLayout.from_value(tmp_path),
        services=lambda: [{"id": key, "health": {"state": value}} for key, value in states.items()],
    )
    code, _, errors = _run(["--workspace", str(tmp_path), "mcp-paths", "list"], client)
    assert code == 2
    assert expected in errors


def test_unknown_service_names_are_listed_one_per_line(tmp_path):
    def runtime(*_args, **_kwargs):
        raise ManagerApiError(
            404,
            {
                "error": {
                    "message": "Unknown service or component name: nope.",
                    "details": {
                        "known_service_ids": ["pandrator.api"],
                        "known_component_ids": ["pandrator"],
                    },
                }
            },
        )

    code, _, errors = _run(
        ["--workspace", str(tmp_path), "runtime-start", "nope"],
        SimpleNamespace(runtime=runtime),
    )
    assert code == 2
    assert errors.splitlines()[1:] == ["Use one of these:", "  pandrator", "  pandrator.api"]


def _planned(tmp_path, *arguments, stored=None):
    sent = []

    def create_plan(kind, desired, **_):
        sent.append((kind, desired))
        return {"tasks": []}

    client = SimpleNamespace(
        status=lambda: {"configuration_revision": 1},
        components=lambda: (
            [{"definition": {"id": "audio_cpp"}, "desired": stored}] if stored else []
        ),
        create_plan=create_plan,
    )
    code, _, errors = _run(["--workspace", str(tmp_path), *arguments], client)
    return code, errors, sent


def test_model_flags_select_audio_cpp_and_keep_its_settings(tmp_path):
    stored = {"compute": "cuda", "options": {"models": ["old"], "drama3_memory": "disk"}}
    code, _, sent = _planned(
        tmp_path, "plan", "--model", "a", "--model", "b", stored=stored
    )
    assert code == 0
    (kind, desired), = sent
    assert kind == OperationKind.INSTALL
    assert desired["audio_cpp"].compute.value == "cuda"
    assert desired["audio_cpp"].options == {"models": ["a", "b"], "drama3_memory": "disk"}

    code, _, sent = _planned(
        tmp_path, "update", "--component", "audio_cpp:cpu", "--add-model", "c", stored=stored
    )
    assert code == 0
    assert sent[0][1]["audio_cpp"].options == {"add_models": ["c"], "drama3_memory": "disk"}


def test_both_model_flags_are_refused_in_words(tmp_path):
    code, errors, sent = _planned(tmp_path, "install", "--model", "a", "--add-model", "b")
    assert code == 2 and not sent
    assert "Use --model or --add-model, not both" in errors


def test_a_withdrawn_model_asked_for_by_name_is_refused_with_the_reason(tmp_path):
    withdrawn = "longcat_audiodit2_nar_3_5b_dmdr_f16"
    _code, errors, sent = _planned(tmp_path, "install", "--model", withdrawn)
    assert not sent
    assert f"{withdrawn} is not offered: with audio.cpp 0.9.9 it speaks noise" in errors


def test_models_lists_the_shipped_data_without_a_manager(tmp_path):
    code, output, _ = _run(["--workspace", str(tmp_path), "models", "--language", "pl"])
    assert code == 0
    line = next(line for line in output.splitlines() if line.startswith("chatterbox_q8_0 "))
    assert "Chatterbox Q8_0" in line and "pl" in line and "commercial use" in line
    assert "GB" in line
    _, everything, _ = _run(["--workspace", str(tmp_path), "models"])
    assert "stable_audio" not in everything and "yue2" not in everything
    code, output, errors = _run(["--workspace", str(tmp_path), "models", "--installed"])
    assert code == 0 and not output and "No models match." in errors
    assert not (tmp_path / "Pandrator").exists()
