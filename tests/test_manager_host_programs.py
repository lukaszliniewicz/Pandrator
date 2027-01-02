"""The packaged Manager brings libraries of its own, which no other program may find."""

from __future__ import annotations

import ast
import os
import stat
from pathlib import Path

import pytest

import pandrator_manager
from pandrator_manager import autostart, tray_lifecycle, user_scope
from pandrator_manager.components import graphics_card
from pandrator_manager.computer import ComputerProbe
from pandrator_manager.context import WorkspaceLayout

ROOT = Path(pandrator_manager.__file__).parent
STARTERS = {"run", "Popen", "call", "check_call", "check_output"}
# The Manager's own packaged program, which sets its libraries itself and keeps
# the folder it unpacks into.
OWN_PROGRAMS = {
    ("control_files.py", "restart_previous_manager"),
    ("releases/handoff.py", "_probe_new_runtime"),
}


def _calls_without_an_environment(path: Path):
    def visit(node, function):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            function = node.name
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in STARTERS
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "subprocess"
            and "env" not in {keyword.arg for keyword in node.keywords}
            # ``**options`` of the tray hold an environment.
            and not (function == "start_again" or "_tray_command" in ast.dump(node))
        ):
            yield function
        for child in ast.iter_child_nodes(node):
            yield from visit(child, function)

    yield from visit(ast.parse(path.read_text(encoding="utf-8")), "")


def test_every_program_gets_an_environment_that_somebody_chose():
    found = {
        (path.relative_to(ROOT).as_posix(), function)
        for path in ROOT.rglob("*.py")
        for function in _calls_without_an_environment(path)
    }
    assert found == OWN_PROGRAMS, (
        "Give a program of the system env=host_process_environment(): inside the packaged "
        "Manager it otherwise finds the Manager's libraries and may not start."
    )


@pytest.fixture
def newer_system(tmp_path, monkeypatch):
    """Programs that end, as on Fedora 44, when they find the Manager's OpenSSL."""

    programs = tmp_path / "bin"
    programs.mkdir()

    def add(name, answer):
        path = programs / name
        path.write_text(
            "#!/bin/sh\n"
            'case "$LD_LIBRARY_PATH" in *_MEI*) echo "OPENSSL_3.4.0 not found" >&2; exit 1;; esac\n'
            f"cat <<'END'\n{answer}\nEND\n",
            encoding="utf-8",
        )
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return str(path)

    monkeypatch.setenv("PATH", os.pathsep.join((str(programs), "/usr/bin", "/bin")))
    monkeypatch.setenv("LD_LIBRARY_PATH", str(tmp_path / "state/temp/process-1/_MEIabc123"))
    monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)
    return add


@pytest.mark.skipif(os.name == "nt", reason="systemd")
def test_systemd_answers_the_packaged_manager(newer_system, tmp_path):
    program = newer_system("systemctl", "cgroup")
    assert tray_lifecycle.service_goes_on_without_its_tray("app-tray@autostart.service")
    assert user_scope._systemctl("show", "app-tray@autostart.service") == "cgroup\n"

    newer_system("systemctl", "enabled")
    login = autostart.LinuxSystemdAutostart(WorkspaceLayout.from_value(tmp_path / "workspace"))
    login.systemctl = program
    assert login._systemctl_state("is-enabled") == "enabled"
    login._systemctl("daemon-reload")


@pytest.mark.skipif(os.name == "nt", reason="a shell script stands in for vulkaninfo")
def test_the_graphics_card_is_found_by_the_packaged_manager(newer_system, monkeypatch):
    newer_system(
        "vulkaninfo",
        "GPU0:\n\tvendorID = 0x10de\n\tdeviceID = 0x2204\n"
        "\tdeviceType = PHYSICAL_DEVICE_TYPE_DISCRETE_GPU\n\tdeviceName = A Card",
    )
    newer_system("nvidia-smi", "")
    monkeypatch.setattr(graphics_card, "_probe_linux_drm", lambda **_options: [])
    monkeypatch.setattr(graphics_card.sys, "platform", "linux")
    probe = ComputerProbe()
    probe._probe()
    assert [card["name"] for card in probe._devices] == ["A Card"]
