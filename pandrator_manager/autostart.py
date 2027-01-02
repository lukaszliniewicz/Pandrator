"""Explicit per-user manager autostart adapters for Windows and Linux."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from .context import WorkspaceLayout
from .desktop import host_process_environment
from .launcher_runtime import installed_launcher

START_AT_LOGIN_SETTING = "start_at_login"
WINDOWS_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def windows_run_value_name(layout: WorkspaceLayout, prefix: str) -> str:
    suffix = hashlib.sha256(str(layout.workspace).encode("utf-8")).hexdigest()[:10]
    return f"{prefix}-{suffix}"


def windows_run_location(name: str) -> str:
    return f"HKCU\\{WINDOWS_RUN_KEY}\\{name}"


def write_windows_run_value(
    name: str,
    command: tuple[str, ...] | list[str],
) -> str:
    import winreg

    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER,
        WINDOWS_RUN_KEY,
        0,
        winreg.KEY_SET_VALUE,
    ) as key:
        winreg.SetValueEx(
            key,
            name,
            0,
            winreg.REG_SZ,
            subprocess.list2cmdline(list(command)),
        )
    return windows_run_location(name)


def delete_windows_run_value(name: str) -> None:
    """Remove the entry; an entry that Windows keeps is an ``OSError``."""

    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            WINDOWS_RUN_KEY,
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            winreg.DeleteValue(key, name)
    except FileNotFoundError:
        pass


def read_windows_run_value(name: str) -> str | None:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, WINDOWS_RUN_KEY) as key:
            value, _kind = winreg.QueryValueEx(key, name)
    except (FileNotFoundError, OSError):
        return None
    return value if isinstance(value, str) else None


def read_start_at_login_preference(layout: WorkspaceLayout) -> bool | None:
    """Read the stored choice for starting Pandrator at login, if one was made."""

    if not layout.database.is_file():
        return None
    try:
        uri = layout.database.resolve(strict=True).as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as connection:
            row = connection.execute(
                "SELECT value_json FROM settings WHERE key=?",
                (START_AT_LOGIN_SETTING,),
            ).fetchone()
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return None
    if row is None:
        return None
    try:
        value = json.loads(row[0])
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, bool) else None


@dataclass(frozen=True, slots=True)
class AutostartStatus:
    supported: bool
    installed: bool
    path: str | None
    message: str = ""
    enabled: bool | None = None
    active: bool | None = None


def _manager_start_command(layout: WorkspaceLayout) -> tuple[str, ...]:
    stable = installed_launcher(layout)
    if stable is not None:
        return (
            str(stable.executable),
            "start",
            "--workspace",
            str(layout.workspace),
        )
    return (
        sys.executable,
        "-m",
        "pandrator_manager.cli",
        "--workspace",
        str(layout.workspace),
        "start-manager",
    )


def _atomic_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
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


class WindowsAutostart:
    def __init__(
        self,
        layout: WorkspaceLayout,
        *,
        startup_directory: Path | None = None,
    ) -> None:
        self.layout = layout
        self.startup_directory = startup_directory or (
            Path(os.environ["APPDATA"])
            / "Microsoft"
            / "Windows"
            / "Start Menu"
            / "Programs"
            / "Startup"
        )
        suffix = hashlib.sha256(str(layout.workspace).encode("utf-8")).hexdigest()[:10]
        self.value_name = f"PandratorManager-{suffix}"
        self.path = windows_run_location(self.value_name)
        self.legacy_path = self.startup_directory / f"PandratorManager-{suffix}.cmd"

    def _remove_legacy(self) -> None:
        try:
            self.legacy_path.unlink()
        except FileNotFoundError:
            pass

    def install(self, *, activate: bool = False) -> AutostartStatus:
        del activate
        write_windows_run_value(
            self.value_name,
            _manager_start_command(self.layout),
        )
        self._remove_legacy()
        return self.status()

    def remove(self) -> AutostartStatus:
        delete_windows_run_value(self.value_name)
        self._remove_legacy()
        return self.status()

    def restore(self, *, enabled: bool | None = None) -> AutostartStatus:
        del enabled
        return self.install(activate=False)

    def refresh_existing(self) -> bool:
        """Move an older batch entry to the Run key, or update its command."""

        command = _manager_start_command(self.layout)
        expected = subprocess.list2cmdline(list(command))
        current = read_windows_run_value(self.value_name)
        legacy = self.legacy_path.is_file()
        if current is None and not legacy:
            return False
        changed = False
        if current != expected:
            write_windows_run_value(self.value_name, command)
            changed = True
        if legacy:
            self._remove_legacy()
            changed = True
        return changed

    def status(self) -> AutostartStatus:
        current = read_windows_run_value(self.value_name)
        installed = current is not None or self.legacy_path.is_file()
        return AutostartStatus(
            supported=True,
            installed=installed,
            path=self.path,
            enabled=installed,
        )


class LinuxSystemdAutostart:
    def __init__(
        self,
        layout: WorkspaceLayout,
        *,
        unit_directory: Path | None = None,
        systemctl: str | None = None,
    ) -> None:
        self.layout = layout
        self.unit_directory = unit_directory or (
            Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "systemd" / "user"
        )
        suffix = hashlib.sha256(str(layout.workspace).encode("utf-8")).hexdigest()[:10]
        self.unit_name = f"pandrator-manager-{suffix}.service"
        self.path = self.unit_directory / self.unit_name
        self.systemctl = systemctl or shutil.which("systemctl")

    @staticmethod
    def _unit_quote(value: str) -> str:
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'

    def _unit_content(self) -> str:
        program, *arguments = _manager_start_command(self.layout)
        # systemd reads "$name" in the arguments as a variable, not in the program.
        command = [program, *(value.replace("$", "$$") for value in arguments)]
        return "\n".join(
            (
                "[Unit]",
                "Description=Pandrator Manager",
                "After=network-online.target",
                "",
                "[Service]",
                "Type=oneshot",
                "RemainAfterExit=yes",
                "KillMode=process",
                "ExecStart=" + " ".join(self._unit_quote(value) for value in command),
                "",
                "[Install]",
                "WantedBy=default.target",
                "",
            )
        )

    def install(self, *, activate: bool = False) -> AutostartStatus:
        _atomic_text(self.path, self._unit_content())
        if activate:
            if not self.systemctl:
                raise RuntimeError("systemctl is unavailable; unit was written but not enabled.")
            self._systemctl("daemon-reload")
            self._systemctl("enable", "--now", self.unit_name)
        return self.status()

    def refresh_existing(self) -> bool:
        """Rewrite the installed unit when its text differs from the new form."""

        if self.path.is_symlink() or not self.path.is_file():
            return False
        try:
            current = self.path.read_text(encoding="utf-8")
        except OSError:
            return False
        content = self._unit_content()
        if current == content:
            return False
        _atomic_text(self.path, content)
        return True

    def remove(self) -> AutostartStatus:
        if self.systemctl and self.path.exists():
            self._systemctl("disable", "--now", self.unit_name, check=False)
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        if self.systemctl:
            self._systemctl("daemon-reload", check=False)
        return self.status()

    def restore(self, *, enabled: bool | None = None) -> AutostartStatus:
        self.install(activate=False)
        if enabled and self.systemctl:
            self._systemctl("daemon-reload")
            self._systemctl("enable", self.unit_name)
        return self.status()

    def _systemctl(self, *arguments: str, check: bool = True) -> None:
        executable = self.systemctl
        if not executable:
            raise RuntimeError("systemctl is unavailable.")
        subprocess.run(
            [executable, "--user", *arguments],
            env=host_process_environment(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            shell=False,
            timeout=60,
            check=check,
        )

    def status(self) -> AutostartStatus:
        supported = bool(self.systemctl)
        enabled: bool | None = None
        active: bool | None = None
        if self.systemctl and self.path.is_file():
            enabled = self._systemctl_state("is-enabled") == "enabled"
            active = self._systemctl_state("is-active") == "active"
        return AutostartStatus(
            supported=supported,
            installed=self.path.is_file(),
            path=str(self.path),
            message="" if supported else "systemd user services are unavailable.",
            enabled=enabled,
            active=active,
        )

    def _systemctl_state(self, action: str) -> str:
        executable = self.systemctl
        if not executable:
            return ""
        try:
            result = subprocess.run(
                [executable, "--user", action, self.unit_name],
                env=host_process_environment(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                shell=False,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        return result.stdout.strip().lower()


def autostart_adapter(
    layout: WorkspaceLayout,
    **overrides,
) -> WindowsAutostart | LinuxSystemdAutostart:
    if os.name == "nt":
        return WindowsAutostart(layout, **overrides)
    if sys.platform.startswith("linux"):
        return LinuxSystemdAutostart(layout, **overrides)
    raise RuntimeError("Manager autostart is not supported on this platform.")
