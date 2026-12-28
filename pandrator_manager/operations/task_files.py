"""Atomic file writers used by staged operation tasks."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from ..control_files import atomic_write


def _atomic_text(path: Path, content: str) -> None:
    atomic_write(path, content)
    if os.name != "nt" and content.startswith("#!"):
        path.chmod(path.stat().st_mode | 0o755)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()
