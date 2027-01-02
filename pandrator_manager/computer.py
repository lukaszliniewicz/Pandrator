"""What the computer has, so the pages can say which models will run on it."""

from __future__ import annotations

import logging
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any

import psutil

from .components import graphics_card
from .desktop import host_process_environment

PROBE_SECONDS = 5.0


def free_bytes(folder: Path) -> int | None:
    """Free space where ``folder`` is, or will be."""

    for candidate in (folder, *folder.parents):
        try:
            return shutil.disk_usage(candidate).free
        except OSError:
            continue
    return None


def _described(device: dict[str, Any], memory_bytes: int | None) -> dict[str, Any]:
    integrated = graphics_card.is_integrated(device)
    vram = int(device.get("vram_mb") or 0) * 1024 * 1024
    if device.get("vendor") == "Apple":
        # Apple's graphics share the computer's memory.
        vram = memory_bytes or 0
    return {
        "name": device.get("name"),
        "memory_bytes": vram or None,
        "integrated": integrated,
    }


class ComputerProbe:
    """Look for graphics cards once, on a thread of its own."""

    def __init__(self) -> None:
        self._done = threading.Event()
        self._lock = threading.Lock()
        self._started: float | None = None
        self._devices: list[dict[str, Any]] = []

    def start(self) -> None:
        with self._lock:
            if self._started is not None:
                return
            self._started = time.monotonic()
        threading.Thread(target=self._probe, name="pandrator-manager-computer", daemon=True).start()

    def _probe(self) -> None:
        try:
            self._devices = list(graphics_card.probe_gpu(host_process_environment())["devices"])
        except Exception:
            logging.exception("Could not look for graphics cards")
        finally:
            self._done.set()

    def describe(self, workspace: Path) -> dict[str, Any]:
        """``graphics`` is None only while the first look is taking too long."""

        self.start()
        assert self._started is not None
        ready = self._done.wait(max(0.0, self._started + PROBE_SECONDS - time.monotonic()))
        try:
            memory: int | None = int(psutil.virtual_memory().total)
        except (OSError, psutil.Error):
            memory = None
        return {
            "graphics": (
                [_described(device, memory) for device in self._devices] if ready else None
            ),
            "processor_threads": os.cpu_count(),
            "memory_bytes": memory,
            "free_bytes": free_bytes(workspace),
            "workspace": str(workspace),
        }
