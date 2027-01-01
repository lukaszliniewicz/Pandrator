"""Let the tray start itself again when its Manager has become newer.

The Manager renews the launcher and brings its tray along, where it can. It
cannot when it was started without a desktop, or when the system would end it
together with the tray. The tray then goes on with old code, and as long as it
runs from the launcher, that one stays old as well.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .._version import __version__
from ..context import WorkspaceLayout
from ..environments.temporary import claim_process_temporary, discard_process_temporary
from ..launcher_runtime import (
    launcher_renewal_needed,
    recorded_launcher_version,
    refresh_stable_launcher,
    version_is_newer,
)
from ..releases.bundles import active_manager_bundle
from ..tray_autostart import _tray_command

_LOGGER = logging.getLogger(__name__)

# The Manager version that the tray was started again for, so that it does so once.
RESTARTED_FOR = "PANDRATOR_TRAY_RESTARTED_FOR"
# The Manager brings its tray along within a few seconds after its own start.
PATIENCE_SECONDS = 90.0
# The tray before this one ends within moments; its launcher is renewed then.
_LEAVING_SECONDS = 60.0


class NewerManagerWatch:
    """Whether the Manager has been newer than this tray, and idle, for long enough."""

    def __init__(
        self,
        restarted_for: str | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._restarted_for = restarted_for
        self._clock = clock
        self._since: float | None = None

    def due(self, manager_version: str | None, *, idle: bool) -> bool:
        if (
            not idle
            or not version_is_newer(manager_version, __version__)
            or manager_version == self._restarted_for
        ):
            self._since = None
            return False
        now = self._clock()
        if self._since is None:
            self._since = now
        return now - self._since >= PATIENCE_SECONDS


def newer_tray_command(layout: WorkspaceLayout, manager_version: str) -> tuple[str, ...] | None:
    """The tray of this Manager, or None when only the old one is there."""

    if not getattr(sys, "frozen", False):
        # The installed package, which has been updated in its place.
        return _tray_command(layout)
    recorded = recorded_launcher_version(layout)
    if recorded is not None and not version_is_newer(manager_version, recorded):
        return _tray_command(layout)
    active = active_manager_bundle(layout)
    if (
        active is None
        or active.metadata.version != manager_version
        or active.metadata.runtime_kind != "native_launcher"
    ):
        return None
    return (str(active.python), "tray", "--workspace", str(layout.workspace))


def start_again(
    command: Sequence[str],
    manager_version: str,
    options: Mapping[str, Any],
    temporary_folder: Path | None,
) -> bool:
    """Run ``command`` in place of this tray; False when it could not be started.

    On Linux it takes over this very process. The system may end everything
    that the tray has started, the Manager included, once the tray's first
    process has gone. Windows cannot do that and does not end anything, so
    there the new tray is started beside this one, which then ends.
    """

    environment = {**options["env"], RESTARTED_FOR: manager_version}
    _LOGGER.info("Manager %s is newer than this tray, which starts again.", manager_version)
    try:
        if os.name == "nt":
            process = subprocess.Popen(list(command), **{**options, "env": environment})
            claim_process_temporary(temporary_folder, process)
            return True
        if options.get("cwd"):
            os.chdir(options["cwd"])
        os.execve(command[0], list(command), environment)
    except OSError as error:
        _LOGGER.warning("The desktop tray could not start again: %s", error)
    discard_process_temporary(temporary_folder)
    return False


def finish_launcher_renewal(layout: WorkspaceLayout) -> None:
    """Renew the launcher that the tray before this one had kept in use."""

    until = time.monotonic() + _LEAVING_SECONDS
    while (renewed := refresh_stable_launcher(layout)) is None:
        # On Windows the tray before may still be on its way out.
        if not launcher_renewal_needed(layout) or time.monotonic() >= until:
            return
        time.sleep(1)
    try:
        from ..desktop_entry import install_desktop_entry

        install_desktop_entry(layout, renewed.executable)
    except Exception as error:
        _LOGGER.warning("Could not write the application menu entry: %s", error)
