"""A systemd scope of its own for the Manager that the desktop tray starts.

A desktop runs the tray as a unit of the person's systemd, and everything that
the tray starts belongs to that unit: whoever stops or restarts the tray would
stop the Manager, Pandrator and the speech services with it.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path

from .context import WorkspaceLayout
from .desktop import host_process_environment
from .tray_lifecycle import service_goes_on_without_its_tray

_LOGGER = logging.getLogger(__name__)

# systemd answers in milliseconds. One that does not must not keep the Manager away.
_ENTER_SECONDS = 10.0
_SYSTEMCTL_SECONDS = 10.0
_STARTED_BY = "Pandrator Manager, started by "


def _scope_name(layout: WorkspaceLayout) -> str:
    suffix = hashlib.sha256(str(layout.workspace).encode("utf-8")).hexdigest()[:10]
    return f"pandrator-manager-{suffix}"


def _user_unit(pid: int | str = "self") -> str | None:
    """The service or scope of the person's own systemd that a process belongs to.

    Anything else, such as the session of a desktop without systemd, ends by
    other rules at logout, and what runs there is left where it is.
    """

    if not sys.platform.startswith("linux"):
        return None
    try:
        groups = Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8")
    except OSError:
        return None
    for line in groups.splitlines():
        _number, controllers, path = (line.split(":", 2) + ["", ""])[:3]
        unit = path.rpartition("/")[2]
        if (
            controllers in {"", "name=systemd"}
            and f"/user@{os.getuid()}.service/" in path
            and unit.endswith((".service", ".scope"))
        ):
            return unit
    return None


def _systemctl(*arguments: str) -> str:
    try:
        answer = subprocess.run(
            ["systemctl", "--user", *arguments],
            env=host_process_environment(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_SYSTEMCTL_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return answer.stdout


def _properties(answer: str) -> dict[str, str]:
    return dict(line.split("=", 1) for line in answer.splitlines() if "=" in line)


def start_in_own_scope(
    layout: WorkspaceLayout,
    command: Sequence[str],
    start: Callable[[list[str]], subprocess.Popen],
) -> subprocess.Popen | None:
    """Start ``command`` beside this process's unit; None where that does not work.

    ``systemd-run`` opens the scope and then becomes the command, so that the
    process is the one that ``start`` returns.
    """

    starter = _user_unit()
    program = shutil.which("systemd-run")
    name = _scope_name(layout)
    if starter is None or program is None or starter.startswith(name):
        return None
    if any("$" in argument for argument in command):
        # Some versions put a variable in the place of a name with a dollar sign.
        _LOGGER.warning(
            "The folder's name has a dollar sign, so the Manager starts without a scope."
        )
        return None
    known = _properties(_systemctl("show", starter, "--property=PartOf,Slice"))
    if not known:
        _LOGGER.warning(
            "systemd did not say what ends the tray at logout, so the Manager starts without a scope."
        )
        return None
    options = [f"--slice={known['Slice']}"] if known.get("Slice") else []
    # The desktop's session, with which the tray's unit ends at logout.
    options.extend(f"--property=PartOf={unit}" for unit in known.get("PartOf", "").split())
    # The name is taken while a service of an earlier Manager still runs.
    for scope in (name, f"{name}-{uuid.uuid4().hex[:8]}"):
        process = start(
            [
                program,
                "--user",
                "--scope",
                "--quiet",
                "--collect",
                f"--unit={scope}",
                f"--description={_STARTED_BY}{starter}",
                *options,
                "--",
                *command,
            ]
        )
        deadline = time.monotonic() + _ENTER_SECONDS
        while process.poll() is None:
            if _user_unit(process.pid) == f"{scope}.scope":
                return process
            if time.monotonic() >= deadline:
                process.kill()
                process.wait()
                _LOGGER.warning("systemd did not open a scope for the Manager in time.")
                return None
            time.sleep(0.02)
    _LOGGER.warning("systemd did not open a scope for the Manager, which starts without one.")
    return None


def end_what_ends_with_the_tray(layout: WorkspaceLayout) -> None:
    """Stop the Manager's scope where quitting the tray has always stopped the Manager.

    That is so where the desktop runs the tray as a service that systemd ends
    with its first process, and for a Manager that this service has started.
    """

    unit = _user_unit()
    if unit is None:
        return
    answer = _systemctl("show", f"{_scope_name(layout)}*.scope", "--property=Id,Description")
    known = [_properties(block) for block in answer.split("\n\n")]
    started_by = {
        scope.get("Id", ""): scope.get("Description", "").removeprefix(_STARTED_BY)
        for scope in known
    }
    # After an update the Manager starts the tray again, which is then in its scope.
    service = started_by.get(unit, unit)
    if not service.endswith(".service") or service_goes_on_without_its_tray(service):
        return
    for scope, starter in started_by.items():
        if scope and starter == service:
            _systemctl("stop", "--no-block", scope)
