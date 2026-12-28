"""Find audio.cpp's command-line program and say what it can run on.

A leaf module: both the audio tools and Qwen alignment use it.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

_BACKENDS_LINE = re.compile(r"(?im)^\s*backends\s*:\s*([^\r\n]*)$")
_PROBE_TIMEOUT_SECONDS = 5.0
_lock = threading.Lock()
_backends: dict[tuple[str, int, int], frozenset[str]] = {}


def find_cli(configured: str) -> Path | None:
    """Return the configured program, the managed slot's, or the one on PATH.

    The managed slot keeps it at its root, or in ``cli/`` when it was taken
    from a second archive.
    """

    explicit = configured or os.environ.get("AUDIO_CPP_CLI", "")
    if explicit.strip():
        return Path(explicit.strip()).expanduser()
    name = "audiocpp_cli.exe" if os.name == "nt" else "audiocpp_cli"
    workspace = os.environ.get("PANDRATOR_WORKSPACE", "")
    if workspace:
        pointer = Path(workspace) / "Pandrator/services/audio_cpp/current.json"
        try:
            slot = Path(json.loads(pointer.read_text(encoding="utf-8"))["path"])
            at_root = slot / name
            in_folder = slot / "cli" / name
            return in_folder if not at_root.is_file() and in_folder.is_file() else at_root
        except (OSError, ValueError, KeyError, TypeError):
            pass
    found = shutil.which("audiocpp_cli")
    return Path(found) if found else None


def compiled_backends(executable: Path) -> frozenset[str]:
    """The backends the program says it was built with; empty if unknown."""

    try:
        status = executable.stat()
    except OSError:
        return frozenset()
    key = (str(executable), status.st_mtime_ns, status.st_size)
    with _lock:
        if key in _backends:
            return _backends[key]
    try:
        completed = subprocess.run(
            [str(executable), "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return frozenset()
    output = completed.stdout if isinstance(completed.stdout, str) else ""
    match = _BACKENDS_LINE.search(output)
    if match is None:
        return frozenset()
    result = frozenset(
        item.lower() for item in re.split(r"[,\s]+", match.group(1)) if item
    )
    with _lock:
        _backends[key] = result
    return result


def usable_backend(executable: Path, backend: str) -> str:
    """Turn ``cuda`` into ``best`` for a program built without CUDA."""

    if backend != "cuda":
        return backend
    built = compiled_backends(executable)
    return "best" if built and "cuda" not in built else backend
