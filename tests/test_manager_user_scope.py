"""The Manager's own systemd scope. Nothing here talks to the systemd of this computer."""

from __future__ import annotations

from types import SimpleNamespace
from unittest import mock

import pytest

from pandrator_manager import tray, user_scope
from pandrator_manager.context import WorkspaceLayout

TRAY = "app-tray@autostart.service"
COMMAND = ["/opt/manager", "daemon", "--workspace", "/home/someone"]


@pytest.fixture
def layout(tmp_path):
    selected = WorkspaceLayout.from_value(tmp_path / "workspace")
    selected.ensure_base_directories()
    return selected


class _Process:
    """A systemd-run that opens its scope, refuses, or never answers."""

    def __init__(self, pid, command, outcome):
        self.pid = pid
        self.command = command
        self.outcome = outcome
        self.killed = False

    @property
    def unit(self):
        name = next(item for item in self.command if item.startswith("--unit="))
        return f"{name.removeprefix('--unit=')}.scope" if self.outcome == "opens" else TRAY

    def poll(self):
        return 1 if self.outcome == "refuses" or self.killed else None

    def kill(self):
        self.killed = True

    def wait(self):
        return 1


@pytest.fixture
def systemd(monkeypatch):
    """What systemd does with each attempt, and what it has been asked."""

    state = SimpleNamespace(
        starter=TRAY,
        outcomes=[],
        processes={},
        asked=[],
        answers={"PartOf,Slice": "PartOf=graphical-session.target\nSlice=app.slice\n"},
    )

    def start(command):
        process = _Process(1000 + len(state.processes), command, state.outcomes.pop(0))
        state.processes[process.pid] = process
        return process

    def unit(pid="self"):
        return state.starter if pid == "self" else state.processes[pid].unit

    def systemctl(*arguments):
        state.asked.append(arguments)
        return state.answers.get(arguments[-1].removeprefix("--property="), "")

    state.start = start
    monkeypatch.setattr(user_scope, "_user_unit", unit)
    monkeypatch.setattr(user_scope, "_systemctl", systemctl)
    monkeypatch.setattr(user_scope.shutil, "which", lambda _name: "/usr/bin/systemd-run")
    return state


def test_the_manager_gets_a_scope_that_ends_with_the_session(layout, systemd):
    systemd.outcomes = ["opens"]
    process = user_scope.start_in_own_scope(layout, COMMAND, systemd.start)
    assert process is systemd.processes[1000]
    command = process.command
    split = command.index("--")
    assert command[split + 1 :] == COMMAND
    assert command[:3] == ["/usr/bin/systemd-run", "--user", "--scope"]
    assert f"--unit={user_scope._scope_name(layout)}" in command[:split]
    assert "--property=PartOf=graphical-session.target" in command[:split]
    assert "--slice=app.slice" in command[:split]


def test_a_name_that_is_taken_is_no_reason_to_go_without(layout, systemd):
    """A service of the Manager before still runs in its scope."""

    systemd.outcomes = ["refuses", "opens"]
    process = user_scope.start_in_own_scope(layout, COMMAND, systemd.start)
    assert process is systemd.processes[1001]
    assert process.unit.startswith(f"{user_scope._scope_name(layout)}-")


def test_without_an_answer_about_the_logout_there_is_no_scope(layout, systemd):
    systemd.answers.clear()
    assert user_scope.start_in_own_scope(layout, COMMAND, systemd.start) is None
    assert not systemd.processes


@pytest.mark.parametrize("outcomes", [["refuses", "refuses"], ["hangs"]])
def test_without_a_scope_the_manager_starts_as_before(layout, systemd, monkeypatch, outcomes):
    monkeypatch.setattr(user_scope, "_ENTER_SECONDS", 0.05)
    systemd.outcomes = list(outcomes)
    assert user_scope.start_in_own_scope(layout, COMMAND, systemd.start) is None
    assert systemd.outcomes == []
    assert all(process.poll() is not None for process in systemd.processes.values())


@pytest.mark.parametrize("reason", ["no unit", "own scope", "no systemd-run", "dollar sign"])
def test_nothing_is_tried_where_it_makes_no_sense(layout, systemd, monkeypatch, reason):
    command = list(COMMAND)
    if reason == "no unit":
        systemd.starter = None
    elif reason == "own scope":
        systemd.starter = f"{user_scope._scope_name(layout)}-1234.scope"
    elif reason == "no systemd-run":
        monkeypatch.setattr(user_scope.shutil, "which", lambda _name: None)
    else:
        command.append("/home/$USER")
    assert user_scope.start_in_own_scope(layout, command, systemd.start) is None
    assert not systemd.processes


@pytest.mark.parametrize("place", ["its own service", "the Manager's scope"])
@pytest.mark.parametrize("goes_on", [True, False])
def test_quitting_the_tray_ends_what_it_has_always_ended(
    layout, systemd, monkeypatch, goes_on, place
):
    """After an update the Manager brings its tray along into its own scope."""

    monkeypatch.setattr(
        user_scope,
        "service_goes_on_without_its_tray",
        lambda unit: {TRAY: goes_on}[unit],
    )
    name = user_scope._scope_name(layout)
    if place == "the Manager's scope":
        systemd.starter = f"{name}.scope"
    systemd.answers["Id,Description"] = (
        f"Id={name}.scope\nDescription=Pandrator Manager, started by {TRAY}\n\n"
        f"Id={name}-12.scope\nDescription=Pandrator Manager, started by app-other.service\n"
    )
    user_scope.end_what_ends_with_the_tray(layout)
    stopped = [arguments[-1] for arguments in systemd.asked if arguments[0] == "stop"]
    assert stopped == ([] if goes_on else [f"{name}.scope"])


@pytest.mark.parametrize(
    ("groups", "unit"),
    [
        ("0::/user.slice/user-7.slice/user@7.service/app.slice/app-x.service\n", "app-x.service"),
        ("0::/user.slice/user-7.slice/user@7.service/app.slice/app-x.scope\n", "app-x.scope"),
        (
            "5:cpu:/\n1:name=systemd:/user.slice/user-7.slice/user@7.service/a.service\n0::/\n",
            "a.service",
        ),
        ("0::/user.slice/user-7.slice/session-2.scope\n", None),
        ("0::/system.slice/pandrator.service\n", None),
        ("0::/\n", None),
        ("", None),
    ],
)
def test_only_units_of_the_persons_own_systemd_count(monkeypatch, groups, unit):
    monkeypatch.setattr(user_scope.sys, "platform", "linux")
    monkeypatch.setattr(user_scope.os, "getuid", lambda: 7, raising=False)
    monkeypatch.setattr(user_scope.Path, "read_text", lambda _self, encoding=None: groups)
    assert user_scope._user_unit() == unit


@pytest.mark.parametrize("successor", [None, (("new", "tray"), "999.0.0")])
def test_the_tray_asks_for_the_scope_and_ends_it_only_when_it_is_quit(layout, successor):
    client = SimpleNamespace(layout=layout, descriptor=None)

    def show(application):
        application.successor = successor
        return 0

    with (
        mock.patch.object(tray, "tray_available", return_value=(True, "")),
        mock.patch.object(tray.ManagerClient, "ensure_running", return_value=client) as ensure,
        mock.patch.object(tray, "_show", side_effect=show),
        mock.patch.object(tray, "start_again", return_value=True),
        mock.patch.object(tray, "end_what_ends_with_the_tray") as end,
    ):
        assert tray.main(["--workspace", str(layout.workspace)]) == 0
    ensure.assert_called_once_with(layout.workspace, own_scope=True)
    assert end.called is (successor is None)
