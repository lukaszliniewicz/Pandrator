"""Application menu entries for Linux and Windows, per user and without elevation."""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
import sys
import uuid
from collections.abc import Mapping
from pathlib import Path

from ._version import __version__
from .context import WorkspaceLayout
from .control_files import atomic_write
from .launcher_runtime import installed_launcher, stable_launcher_path

LINUX_ENTRY_FILENAME = "pandrator.desktop"
LINUX_ICON_FILENAME = "pandrator.png"
WINDOWS_SHORTCUT_FILENAME = "Pandrator.lnk"
WINDOWS_UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\Pandrator"

_EXEC_RESERVED = frozenset(' \t\n"\'\\><~|&;$*?#()`')


def normalized_system(system: str | None = None) -> str:
    value = (system or sys.platform).casefold()
    if value.startswith(("win", "nt", "cygwin")):
        return "windows"
    if value.startswith(("linux", "posix")):
        return "linux"
    if value.startswith(("darwin", "mac")):
        return "macos"
    return value


def quote_desktop_exec_argument(value: str) -> str:
    """Quote one Exec argument as the Desktop Entry Specification says."""

    text = str(value).replace("%", "%%")
    if text and not any(character in _EXEC_RESERVED for character in text):
        return text
    logical = (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("`", "\\`")
        .replace("$", "\\$")
    )
    # The value is also a key file string, so every backslash in the Exec
    # quoting is written doubled.
    return '"' + logical.replace("\\", "\\\\") + '"'


def desktop_exec_line(command: tuple[str, ...] | list[str]) -> str:
    return " ".join(quote_desktop_exec_argument(argument) for argument in command)


def _home(
    environ: Mapping[str, str] | None = None,
    home: str | os.PathLike[str] | None = None,
) -> Path:
    values = os.environ if environ is None else environ
    if home is not None:
        return Path(home).expanduser().resolve(strict=False)
    configured = str(values.get("HOME") or "").strip()
    return Path(configured or Path.home()).expanduser().resolve(strict=False)


def _linux_data_home(
    environ: Mapping[str, str] | None = None,
    home: str | os.PathLike[str] | None = None,
) -> Path:
    values = os.environ if environ is None else environ
    configured = str(values.get("XDG_DATA_HOME") or "").strip()
    if configured:
        selected = Path(configured).expanduser()
        if selected.is_absolute():
            return selected.resolve(strict=False)
    return _home(values, home) / ".local" / "share"


def linux_desktop_entry_path(
    *,
    environ: Mapping[str, str] | None = None,
    home: str | os.PathLike[str] | None = None,
) -> Path:
    return _linux_data_home(environ, home) / "applications" / LINUX_ENTRY_FILENAME


def linux_icon_path(
    *,
    environ: Mapping[str, str] | None = None,
    home: str | os.PathLike[str] | None = None,
) -> Path:
    return (
        _linux_data_home(environ, home)
        / "icons"
        / "hicolor"
        / "64x64"
        / "apps"
        / LINUX_ICON_FILENAME
    )


def bundled_icon_source() -> Path:
    """The tray mark packaged with the Manager."""

    return Path(__file__).resolve().parent / "tray" / "pandrator-tray.png"


def linux_desktop_entry_content(executable: Path, icon: Path) -> str:
    """The menu entry runs the installed launcher without arguments.

    A new launcher opens Pandrator; a launcher from before the open command
    treats the same invocation as setup and opens the Manager page instead.
    """

    return "\n".join(
        (
            "[Desktop Entry]",
            "Type=Application",
            "Version=1.0",
            "Name=Pandrator",
            "Comment=Open Pandrator",
            f"Exec={desktop_exec_line((str(executable),))}",
            f"Icon={icon}",
            "Terminal=false",
            "Categories=AudioVideo;Audio;Utility;",
            "StartupNotify=true",
            "",
        )
    )


def _resolve_executable(
    layout: WorkspaceLayout,
    executable: Path | None,
) -> Path:
    if executable is not None:
        return Path(executable).expanduser().resolve(strict=False)
    installed = installed_launcher(layout, strict=True)
    if installed is None:  # pragma: no cover - strict raises first
        raise RuntimeError("The installed Pandrator launcher is unavailable.")
    return installed.executable


def _install_linux_entry(
    layout: WorkspaceLayout,
    executable: Path,
    *,
    environ: Mapping[str, str] | None,
    home: str | os.PathLike[str] | None,
) -> Path:
    del layout
    icon = linux_icon_path(environ=environ, home=home)
    icon.parent.mkdir(parents=True, exist_ok=True)
    source = bundled_icon_source()
    if source.is_file():
        shutil.copyfile(source, icon)
    entry = linux_desktop_entry_path(environ=environ, home=home)
    atomic_write(
        entry,
        linux_desktop_entry_content(executable, icon),
    )
    return entry


def _data_home_windows(
    environ: Mapping[str, str] | None = None,
    home: str | os.PathLike[str] | None = None,
) -> Path:
    values = os.environ if environ is None else environ
    configured = str(values.get("APPDATA") or "").strip()
    if configured:
        return Path(configured).expanduser().resolve(strict=False)
    return _home(values, home) / "AppData" / "Roaming"


def windows_start_menu_shortcut_path(
    *,
    environ: Mapping[str, str] | None = None,
    home: str | os.PathLike[str] | None = None,
) -> Path:
    return (
        _data_home_windows(environ, home)
        / "Microsoft"
        / "Windows"
        / "Start Menu"
        / "Programs"
        / WINDOWS_SHORTCUT_FILENAME
    )


def windows_uninstall_values(
    layout: WorkspaceLayout,
    executable: Path,
    *,
    version: str | None = None,
) -> dict[str, str | int]:
    """The values under the per-user Installed apps registry key."""

    uninstall_command = subprocess.list2cmdline(
        [
            str(executable),
            "start",
            "--workspace",
            str(layout.workspace),
            "--open-recovery",
        ]
    )
    return {
        "DisplayName": "Pandrator",
        "DisplayVersion": version or __version__,
        "InstallLocation": str(layout.root),
        "DisplayIcon": f"{executable},0",
        "UninstallString": uninstall_command,
        "NoModify": 1,
        "NoRepair": 1,
    }


def windows_public_directory(
    environ: Mapping[str, str] | None = None,
) -> Path:
    """An ASCII folder for the seed shortcut before the Unicode save."""

    values = os.environ if environ is None else environ
    configured = str(values.get("PUBLIC") or "").strip()
    selected = configured or r"C:\Users\Public"
    try:
        selected.encode("ascii")
    except UnicodeEncodeError:
        selected = r"C:\Users\Public"
    return Path(selected)


def _powershell_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def windows_shortcut_script(
    shortcut: Path,
    target: Path,
    *,
    icon: Path | None = None,
    arguments: str = "",
    temporary_directory: Path | None = None,
) -> str:
    """The full PowerShell script that creates the shortcut through Unicode COM.

    WScript.Shell writes through the ANSI code page, so it only creates a
    plain seed shortcut under an ASCII path.  Shell.Application then sets the
    real target and saves the shortcut to its real (possibly Unicode) place.
    """

    selected_icon = icon or target
    directory = temporary_directory or windows_public_directory()
    seed_name = f"Pandrator-{uuid.uuid4().hex[:12]}.lnk"
    seed_path = str(directory).rstrip("\\/") + "\\" + seed_name
    lines = (
        "$ErrorActionPreference = 'Stop'",
        f"$seedPath = {_powershell_literal(seed_path)}",
        "try {",
        "  $seedShell = New-Object -ComObject WScript.Shell",
        "  $seed = $seedShell.CreateShortcut($seedPath)",
        '  $seed.TargetPath = "$env:SystemRoot\\System32\\cmd.exe"',
        "  $seed.Save()",
        "  $shell = New-Object -ComObject Shell.Application",
        f"  $folder = $shell.NameSpace({_powershell_literal(str(directory))})",
        f"  $item = $folder.ParseName({_powershell_literal(seed_name)})",
        "  $link = $item.GetLink()",
        f"  $link.Path = {_powershell_literal(str(target))}",
        f"  $link.Arguments = {_powershell_literal(arguments)}",
        f"  $link.IconLocation = {_powershell_literal(str(selected_icon) + ',0')}",
        f"  $link.Save({_powershell_literal(str(shortcut))})",
        "} finally {",
        "  Remove-Item -LiteralPath $seedPath -Force -ErrorAction SilentlyContinue",
        "}",
    )
    return "\r\n".join(lines) + "\r\n"


def windows_shortcut_command(script: str) -> list[str]:
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-EncodedCommand",
        encoded,
    ]


def _write_windows_uninstall(
    layout: WorkspaceLayout,
    executable: Path,
) -> None:
    import winreg

    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER,
        WINDOWS_UNINSTALL_KEY,
        0,
        winreg.KEY_SET_VALUE,
    ) as key:
        for name, value in windows_uninstall_values(layout, executable).items():
            winreg.SetValueEx(
                key,
                name,
                0,
                winreg.REG_DWORD if isinstance(value, int) else winreg.REG_SZ,
                value,
            )


def _read_windows_install_location() -> str | None:
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            WINDOWS_UNINSTALL_KEY,
        ) as key:
            value, _kind = winreg.QueryValueEx(key, "InstallLocation")
    except (FileNotFoundError, OSError):
        return None
    return value if isinstance(value, str) else None


def _remove_windows_uninstall() -> None:
    import winreg

    try:
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER,
            WINDOWS_UNINSTALL_KEY,
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            for name in (
                "DisplayName",
                "DisplayVersion",
                "InstallLocation",
                "DisplayIcon",
                "UninstallString",
                "NoModify",
                "NoRepair",
            ):
                try:
                    winreg.DeleteValue(key, name)
                except FileNotFoundError:
                    pass
    except OSError:
        pass
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, WINDOWS_UNINSTALL_KEY)
    except (FileNotFoundError, OSError):
        pass


def _install_windows_entry(
    layout: WorkspaceLayout,
    executable: Path,
    *,
    environ: Mapping[str, str] | None,
    home: str | os.PathLike[str] | None,
) -> Path:
    shortcut = windows_start_menu_shortcut_path(environ=environ, home=home)
    shortcut.parent.mkdir(parents=True, exist_ok=True)
    script = windows_shortcut_script(shortcut, executable)
    command = windows_shortcut_command(script)
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    completed = subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        shell=False,
        check=False,
        creationflags=creationflags,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            "Windows could not create the Start menu shortcut "
            f"(code {completed.returncode})."
        )
    _write_windows_uninstall(layout, executable)
    return shortcut


def install_desktop_entry(
    layout: WorkspaceLayout,
    executable: Path | None = None,
    *,
    system: str | None = None,
    environ: Mapping[str, str] | None = None,
    home: str | os.PathLike[str] | None = None,
) -> Path | None:
    """Write Pandrator's menu entry for this user, without administrator rights."""

    selected_system = normalized_system(system)
    target = _resolve_executable(layout, executable)
    if selected_system == "linux":
        return _install_linux_entry(
            layout,
            target,
            environ=environ,
            home=home,
        )
    if selected_system == "windows":
        return _install_windows_entry(
            layout,
            target,
            environ=environ,
            home=home,
        )
    return None


def _linux_entry_belongs_to(entry: Path, layout: WorkspaceLayout) -> bool:
    """Whether the menu entry's Exec names this installation's launcher."""

    try:
        content = entry.read_text(encoding="utf-8")
    except OSError:
        return False
    executable = stable_launcher_path(layout)
    expected = {
        desktop_exec_line((str(executable),)),
        desktop_exec_line((str(executable.resolve(strict=False)),)),
    }
    for line in content.splitlines():
        if line.startswith("Exec="):
            return line[len("Exec="):] in expected
    return False


def remove_desktop_entry(
    layout: WorkspaceLayout,
    *,
    system: str | None = None,
    environ: Mapping[str, str] | None = None,
    home: str | os.PathLike[str] | None = None,
) -> None:
    """Remove the menu entry this user's installation wrote."""

    selected_system = normalized_system(system)
    if selected_system == "linux":
        entry = linux_desktop_entry_path(environ=environ, home=home)
        if not _linux_entry_belongs_to(entry, layout):
            return
        for path in (entry, linux_icon_path(environ=environ, home=home)):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        return
    if selected_system == "windows":
        location = _read_windows_install_location()
        if location is None or (
            Path(location).expanduser().resolve(strict=False)
            != layout.root.resolve(strict=False)
        ):
            return
        try:
            windows_start_menu_shortcut_path(
                environ=environ,
                home=home,
            ).unlink()
        except FileNotFoundError:
            pass
        _remove_windows_uninstall()
