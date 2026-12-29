"""The programs through which assistants on this computer talk to Pandrator."""

from __future__ import annotations

import os
from pathlib import Path

import psutil

from .identity import normalized_executable


def _serves_an_assistant(arguments: list[str]) -> bool:
    return "mcp-stdio" in arguments or (
        "pandrator_mcp" in arguments and "stdio" in arguments
    )


def assistant_connections(root: Path) -> list[psutil.Process]:
    """This installation's programs that an assistant started and keeps open."""

    folder = normalized_executable(root) + os.sep
    found: list[psutil.Process] = []
    for process in psutil.process_iter():
        try:
            if _serves_an_assistant(process.cmdline()) and normalized_executable(
                process.exe()
            ).startswith(folder):
                found.append(process)
        except (psutil.Error, OSError):
            # Another user's program, or one that has just ended.
            continue
    return found


def stop_assistant_connections(root: Path, *, timeout: float = 5.0) -> int:
    """End them, and return how many there were.

    A desktop assistant holds its program for as long as it runs itself, and
    Windows moves no folder in which a program runs.
    """

    connections = assistant_connections(root)
    for process in connections:
        try:
            process.terminate()
        except psutil.Error:
            continue
    _gone, alive = psutil.wait_procs(connections, timeout=timeout)
    for process in alive:
        try:
            process.kill()
        except psutil.Error:
            continue
    psutil.wait_procs(alive, timeout=timeout)
    return len(connections)
