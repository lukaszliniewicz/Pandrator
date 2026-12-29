"""Application menu entries for Linux and Windows, per user and without elevation."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

from ._version import __version__
from .context import WorkspaceLayout
from .control_files import atomic_write
from .file_lock import FileLock
from .launcher_runtime import installed_launcher, stable_launcher_path
from .windows_shortcut import write_windows_shortcut

LINUX_ENTRY_FILENAME = "pandrator.desktop"
LINUX_ICON_FILENAME = "pandrator.png"
WINDOWS_SHORTCUT_FILENAME = "Pandrator.lnk"
WINDOWS_UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\Pandrator"
WINDOWS_SHORTCUT_VALUE = "StartMenuShortcutOwner"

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


def _windows_value(name: str) -> str | None:
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            WINDOWS_UNINSTALL_KEY,
        ) as key:
            value, _kind = winreg.QueryValueEx(key, name)
    except FileNotFoundError:
        return None
    return value if isinstance(value, str) else None


def _record_windows_shortcut(owner: str) -> None:
    """Say whose the shortcut is: the root of an installation, or "" for nobody's."""

    import winreg

    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER,
        WINDOWS_UNINSTALL_KEY,
        0,
        winreg.KEY_SET_VALUE,
    ) as key:
        winreg.SetValueEx(
            key,
            WINDOWS_SHORTCUT_VALUE,
            0,
            winreg.REG_SZ,
            owner,
        )


def _windows_shortcut_owner() -> str:
    """The installation whose shortcut is in the Start menu."""

    recorded = _windows_value(WINDOWS_SHORTCUT_VALUE)
    if recorded is not None:
        return recorded
    # An older Manager recorded only itself, and wrote both or neither.
    return _windows_value("InstallLocation") or ""


def _forget_windows_uninstall(layout: WorkspaceLayout) -> None:
    """Take this installation off the list, but keep whose the shortcut is."""

    import winreg

    # The place comes last: what a refusal leaves still says whose it is.
    names = [name for name in windows_uninstall_values(layout, Path()) if name != "InstallLocation"]
    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER,
        WINDOWS_UNINSTALL_KEY,
        0,
        winreg.KEY_SET_VALUE,
    ) as key:
        for name in (*names, "InstallLocation"):
            try:
                winreg.DeleteValue(key, name)
            except FileNotFoundError:
                pass


def _remove_windows_uninstall() -> None:
    import winreg

    # With its values in one step: what a refusal leaves still says whose it is.
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, WINDOWS_UNINSTALL_KEY)
    except FileNotFoundError:
        pass


@contextmanager
def _windows_entry_lock(shortcut: Path) -> Iterator[None]:
    """Keep this user's other installations from the entry they share."""

    shortcut.parent.mkdir(parents=True, exist_ok=True)
    lock = FileLock(shortcut.with_suffix(".lock"))
    if not lock.acquire(timeout=20.0):
        raise TimeoutError("another installation of Pandrator is changing its menu entry")
    try:
        yield
    finally:
        lock.release()


def _install_windows_entry(
    layout: WorkspaceLayout,
    executable: Path,
    *,
    environ: Mapping[str, str] | None,
    home: str | os.PathLike[str] | None,
) -> Path:
    # The entry under Installed apps comes first, so that it is there without
    # the shortcut too. Whose shortcut it is, is recorded once it is written;
    # until then it stays with the installation that had it.
    shortcut = windows_start_menu_shortcut_path(environ=environ, home=home)
    with _windows_entry_lock(shortcut):
        _record_windows_shortcut(_windows_shortcut_owner())
        _write_windows_uninstall(layout, executable)
        write_windows_shortcut(shortcut, executable)
        _record_windows_shortcut(str(layout.root))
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


def _is_windows_root(value: str | None, layout: WorkspaceLayout) -> bool:
    return bool(value) and (
        Path(value).expanduser().resolve(strict=False)
        == layout.root.resolve(strict=False)
    )


def _remove_windows_entry(layout: WorkspaceLayout, shortcut: Path) -> None:
    listed = _windows_value("InstallLocation")
    owner = _windows_shortcut_owner()
    had_shortcut = _is_windows_root(owner, layout)
    if had_shortcut:
        shortcut.unlink(missing_ok=True)
    if _is_windows_root(listed, layout):
        if owner and not had_shortcut:
            _record_windows_shortcut(owner)
            _forget_windows_uninstall(layout)
        else:
            _remove_windows_uninstall()
    elif had_shortcut:
        if listed:
            _record_windows_shortcut("")
        else:
            _remove_windows_uninstall()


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
        shortcut = windows_start_menu_shortcut_path(environ=environ, home=home)
        with _windows_entry_lock(shortcut):
            _remove_windows_entry(layout, shortcut)
