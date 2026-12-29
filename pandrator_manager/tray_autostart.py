"""Per-workspace desktop login registration without importing the tray UI."""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
from pathlib import Path

from .autostart import (
    delete_windows_run_value,
    read_start_at_login_preference,
    read_windows_run_value,
    windows_run_location,
    windows_run_value_name,
    write_windows_run_value,
)
from .context import WorkspaceLayout
from .desktop_entry import desktop_exec_line


def _tray_autostart_path(layout: WorkspaceLayout) -> Path:
    suffix = hashlib.sha256(str(layout.workspace).encode("utf-8")).hexdigest()[:10]
    if sys.platform.startswith("win"):
        return (
            Path(os.environ["APPDATA"])
            / "Microsoft"
            / "Windows"
            / "Start Menu"
            / "Programs"
            / "Startup"
            / f"PandratorTray-{suffix}.cmd"
        )
    configured_home = os.environ.get("XDG_CONFIG_HOME")
    config_home = Path(configured_home) if configured_home else Path.home() / ".config"
    return config_home / "autostart" / f"pandrator-tray-{suffix}.desktop"


def _tray_command(layout: WorkspaceLayout) -> tuple[str, ...]:
    from .launcher_runtime import installed_launcher

    installed = installed_launcher(layout)
    if installed is not None:
        return (
            str(installed.executable),
            "tray",
            "--workspace",
            str(layout.workspace),
        )
    if getattr(sys, "frozen", False):
        return (
            str(sys.executable),
            "tray",
            "--workspace",
            str(layout.workspace),
        )
    return (
        str(sys.executable),
        "-m",
        "pandrator_manager.tray",
        "--workspace",
        str(layout.workspace),
    )


def tray_autostart_status(layout: WorkspaceLayout) -> dict[str, object]:
    """Where the tray login entry lives and whether it is installed."""

    if sys.platform.startswith("win"):
        value_name = windows_run_value_name(layout, "PandratorTray")
        return {
            "supported": True,
            # Older versions left a batch file that still starts the tray.
            "installed": read_windows_run_value(value_name) is not None
            or _tray_autostart_path(layout).is_file(),
            "path": windows_run_location(value_name),
        }
    path = _tray_autostart_path(layout)
    return {
        "supported": True,
        "installed": path.is_file(),
        "path": str(path),
    }


def apply_login_start_preference(
    layout: WorkspaceLayout,
    *,
    first_installation: bool,
) -> bool | None:
    """Apply the stored start-at-login choice during a setup.

    A new installation starts with it off.  An existing installation without
    a stored choice keeps the entry it has.  A stored choice is respected.
    """

    preference = read_start_at_login_preference(layout)
    if preference is False or (preference is None and first_installation):
        configure_tray_autostart(layout, enabled=False)
        return False
    if preference is True:
        configure_tray_autostart(layout, enabled=True)
        return True
    return None


def configure_tray_autostart(
    layout: WorkspaceLayout,
    *,
    enabled: bool,
) -> Path | str:
    path = _tray_autostart_path(layout)
    if sys.platform.startswith("win"):
        value_name = windows_run_value_name(layout, "PandratorTray")
        try:
            if enabled:
                location = write_windows_run_value(
                    value_name,
                    _tray_command(layout),
                )
            else:
                delete_windows_run_value(value_name)
                location = windows_run_location(value_name)
        finally:
            # Retire the legacy batch-file integration so login never creates
            # a transient cmd.exe window.
            path.unlink(missing_ok=True)
        return location
    if not enabled:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    command = _tray_command(layout)
    content = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Pandrator Tray\n"
        f"Exec={desktop_exec_line(command)}\n"
        "Terminal=false\n"
        "X-GNOME-Autostart-enabled=true\n"
        "X-KDE-autostart-after=panel\n"
    )
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
        text=True,
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
    return path
