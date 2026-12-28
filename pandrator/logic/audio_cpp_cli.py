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
from dataclasses import dataclass
from pathlib import Path

_BACKENDS_LINE = re.compile(r"(?im)^\s*backends\s*:\s*([^\r\n]*)$")
_VERSION_LINE = re.compile(r"(?m)^\s*audio\.cpp\s*(\d+\.\d+\.\d+)(?:\s|$)")
_PROBE_TIMEOUT_SECONDS = 5.0
_lock = threading.Lock()


@dataclass(frozen=True, slots=True)
class CliProbe:
    version: str | None
    backends: frozenset[str]
    error: str | None = None


_probes: dict[tuple[str, int, int], CliProbe] = {}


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


def probe(executable: Path, *, timeout: float = _PROBE_TIMEOUT_SECONDS) -> CliProbe:
    """Run one version probe and cache only a successful, understood answer."""

    try:
        status = executable.stat()
    except OSError:
        return CliProbe(None, frozenset(), "audio.cpp version probe could not run.")
    try:
        resolved = str(executable.resolve())
    except OSError:
        resolved = str(executable)
    key = (resolved, status.st_mtime_ns, status.st_size)
    with _lock:
        cached = _probes.get(key)
    if cached is not None:
        return cached
    try:
        completed = subprocess.run(
            [str(executable), "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return CliProbe(
            None, frozenset(), f"audio.cpp version probe timed out after {timeout:g} seconds."
        )
    except (OSError, subprocess.SubprocessError):
        return CliProbe(None, frozenset(), "audio.cpp version probe could not run.")
    output = completed.stdout if isinstance(completed.stdout, str) else ""
    match = _VERSION_LINE.search(output) if completed.returncode == 0 else None
    if match is None:
        return CliProbe(None, frozenset(), "Could not determine the audio.cpp version.")
    version = match.group(1)
    backend_match = _BACKENDS_LINE.search(output)
    if backend_match is None:
        backends = frozenset({"cpu"})
    else:
        names = {
            item.strip().lower()
            for item in re.split(r"[,\s]+", backend_match.group(1))
            if item.strip()
        }
        backends = frozenset(names) if names else frozenset()
    try:
        after = executable.stat()
    except OSError:
        return CliProbe(None, frozenset(), "audio.cpp version probe could not run.")
    if (after.st_mtime_ns, after.st_size) != (status.st_mtime_ns, status.st_size):
        return CliProbe(
            None, frozenset(), "audio.cpp runtime changed during version detection; retry."
        )
    result = CliProbe(version, backends)
    with _lock:
        _probes[key] = result
    return result


def compiled_backends(executable: Path) -> frozenset[str]:
    """The backends the program says it was built with; empty if unknown."""
    return probe(executable).backends


def usable_backend(executable: Path, backend: str) -> str:
    """Turn ``cuda`` into ``best`` for a program built without CUDA."""

    if backend != "cuda":
        return backend
    built = compiled_backends(executable)
    return "best" if built and "cuda" not in built else backend
