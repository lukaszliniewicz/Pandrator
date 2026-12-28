"""Write a Windows shortcut through the shell's Unicode interface.

PowerShell's ``WScript.Shell`` writes shortcuts in the ANSI code page, which
loses names such as "Łukasz"; this needs no other program either.
"""

from __future__ import annotations

import ctypes
import os
import uuid
from ctypes import wintypes
from pathlib import Path
from typing import Any

_SHELL_LINK = uuid.UUID("00021401-0000-0000-c000-000000000046")
_ISHELL_LINK_W = uuid.UUID("000214f9-0000-0000-c000-000000000046")
_IPERSIST_FILE = uuid.UUID("0000010b-0000-0000-c000-000000000046")
_CLSCTX_INPROC_SERVER = 1
_COINIT_APARTMENTTHREADED = 2
# Places in the tables of IUnknown, IShellLinkW and IPersistFile.
_QUERY_INTERFACE, _RELEASE = 0, 2
_SET_ARGUMENTS, _SET_ICON_LOCATION, _SET_PATH = 11, 17, 20
_SAVE = 6


def write_windows_shortcut(shortcut: Path, target: Path, *, arguments: str = "") -> None:
    """Create or replace ``shortcut``, which opens ``target`` and has its icon."""

    if os.name != "nt":
        raise OSError("Shortcuts are written on Windows only.")
    winfunctype = getattr(ctypes, "WINFUNCTYPE")  # noqa: B009
    hresult: Any = getattr(ctypes, "HRESULT")  # noqa: B009
    ole32: Any = getattr(ctypes, "OleDLL")("ole32")  # noqa: B009

    def guid(value: uuid.UUID) -> Any:
        return ctypes.create_string_buffer(value.bytes_le, 16)

    def call(instance: Any, place: int, types: tuple[Any, ...], *values: Any) -> None:
        # An HRESULT that means a failure raises OSError with Windows' message.
        table = ctypes.cast(instance, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))
        method = winfunctype(hresult, ctypes.c_void_p, *types)(table[0][place])
        method(instance, *values)

    def release(instance: Any) -> None:
        table = ctypes.cast(instance, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))
        winfunctype(wintypes.ULONG, ctypes.c_void_p)(table[0][_RELEASE])(instance)

    # A thread that has COM already, in either way, keeps it as it is.
    ole32.CoInitializeEx.restype = ctypes.c_long
    initialized = ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED) >= 0
    link, file = ctypes.c_void_p(), ctypes.c_void_p()
    try:
        ole32.CoCreateInstance(
            guid(_SHELL_LINK),
            None,
            wintypes.DWORD(_CLSCTX_INPROC_SERVER),
            guid(_ISHELL_LINK_W),
            ctypes.byref(link),
        )
        text = (wintypes.LPCWSTR,)
        call(link, _SET_PATH, text, str(target))
        call(link, _SET_ARGUMENTS, text, arguments)
        call(link, _SET_ICON_LOCATION, (wintypes.LPCWSTR, ctypes.c_int), str(target), 0)
        call(
            link,
            _QUERY_INTERFACE,
            (ctypes.c_char_p, ctypes.c_void_p),
            guid(_IPERSIST_FILE),
            ctypes.byref(file),
        )
        call(file, _SAVE, (wintypes.LPCWSTR, wintypes.BOOL), str(shortcut), True)
    finally:
        for instance in (file, link):
            if instance:
                release(instance)
        if initialized:
            ole32.CoUninitialize()
