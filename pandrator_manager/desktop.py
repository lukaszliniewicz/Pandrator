"""Desktop integration that does not leak a frozen runtime into host tools."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import webbrowser
from collections.abc import Mapping
from pathlib import Path

HOST_TEMP_MARKER = "PANDRATOR_MANAGER_HOST_TEMP"

_HOST_LIBRARY_PATHS = (
    "LD_LIBRARY_PATH",
    "DYLD_LIBRARY_PATH",
    "LIBPATH",
    "SHLIB_PATH",
)


def _is_frozen_temporary_path(value: str) -> bool:
    """Whether a packaged program unpacked itself there.

    Not only below this process's temporary folder: each packaged Manager has
    one of its own, and a child inherits the paths of its parent.
    """

    return Path(value).name.startswith("_MEI")


def host_process_environment(
    environment: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return an environment safe for host binaries and nested launchers.

    Every program that is not the Manager's own needs it. ``systemctl`` of a
    newer Linux, for one, ends at once when it finds the OpenSSL of the system
    on which the Manager was packaged.

    PyInstaller prepends its extraction directory to ``LD_LIBRARY_PATH``.
    AppImage -> installed-launcher -> tray chains can preserve more than one
    such directory, so restoring only ``LD_LIBRARY_PATH_ORIG`` is insufficient.
    Remove every PyInstaller temporary entry while retaining genuine user and
    system paths.
    """

    selected = dict(os.environ if environment is None else environment)
    selected.pop("_MEIPASS2", None)
    selected.pop("PYTHONHOME", None)
    separator = os.pathsep
    for variable in _HOST_LIBRARY_PATHS:
        original_key = f"{variable}_ORIG"
        raw_value = selected.get(original_key, selected.get(variable, ""))
        retained = [
            value
            for value in str(raw_value).split(separator)
            if value and not _is_frozen_temporary_path(value)
        ]
        if retained:
            selected[variable] = separator.join(retained)
        else:
            selected.pop(variable, None)
        selected.pop(original_key, None)
    marker = selected.pop(HOST_TEMP_MARKER, None)
    if marker is not None:
        try:
            decoded = json.loads(marker)
        except (TypeError, ValueError):
            decoded = None
        if isinstance(decoded, dict):
            entries = decoded
            if set(decoded) == {"variable", "value"} and isinstance(decoded.get("variable"), str):
                entries = {decoded["variable"]: decoded.get("value")}
            for variable, value in entries.items():
                if not isinstance(variable, str) or variable not in {"TMPDIR", "TEMP", "TMP"}:
                    continue
                if isinstance(value, str):
                    selected[variable] = value
                else:
                    selected.pop(variable, None)
    return selected


def _reap(process: subprocess.Popen) -> None:
    try:
        process.wait()
    except OSError:
        pass


def notify_desktop(title: str, message: str) -> bool:
    """Show a desktop notification where the system has a program for it."""

    if sys.platform == "darwin":
        program = shutil.which("osascript")
        command = [
            program,
            "-e",
            "on run argv",
            "-e",
            "display notification (item 1 of argv) with title (item 2 of argv)",
            "-e",
            "end run",
            message,
            title,
        ]
    else:
        program = shutil.which("notify-send")
        command = [program, "--app-name=Pandrator", title, message]
    if program is None:
        return False
    try:
        process = subprocess.Popen(
            [str(part) for part in command],
            env=host_process_environment(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return False
    threading.Thread(target=_reap, args=(process,), daemon=True).start()
    return True


def open_desktop_url(url: str) -> bool:
    """Open an HTTP(S) URL without passing bundled libraries to the desktop."""

    selected = str(url).strip()
    if not selected.startswith(("http://", "https://")):
        return False
    if sys.platform.startswith("linux"):
        opener = shutil.which("xdg-open")
        if opener is None:
            return False
        try:
            process = subprocess.Popen(
                [opener, selected],
                env=host_process_environment(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                shell=False,
                start_new_session=True,
            )
        except OSError:
            return False
        threading.Thread(
            target=_reap,
            args=(process,),
            name=f"pandrator-desktop-open-{process.pid}",
            daemon=True,
        ).start()
        return True
    return bool(webbrowser.open(selected))
