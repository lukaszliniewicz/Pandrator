"""Stand-ins for programs such as ffprobe, which start on Windows too."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def fake_program(path: Path, *, stdout: str = "", stderr: str = "", exit_code: int = 0) -> Path:
    """A program that takes any arguments, writes UTF-8 and ends.

    Windows starts no script by its first line, so there it is a ``.cmd`` file.
    """
    script = path.with_name(f"{path.name}_stand_in.py")
    script.write_text(
        "import sys\n"
        f"sys.stdout.buffer.write({stdout.encode()!r})\n"
        f"sys.stderr.buffer.write({stderr.encode()!r})\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        program = path.with_name(f"{path.name}.cmd")
        program.write_text(
            f'@echo off\n"{sys.executable}" "{script}" %*\n', encoding="utf-8"
        )
        return program
    path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
    path.chmod(0o755)
    return path
