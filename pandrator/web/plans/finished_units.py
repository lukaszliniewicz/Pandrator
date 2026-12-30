"""What an interrupted preparation of a speech plan has finished, and paid for.

The next one asks the language model only for the rest. A unit is found again by
everything that shapes the request, so that a changed sentence, voice note, model
or mode asks anew for what it touches, and for nothing else. The file belongs to
the project and goes when a plan was made from it, or after a month.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from contextlib import suppress
from datetime import timedelta
from pathlib import Path
from typing import Any

from pandrator.runtime import DataPaths

from ..db.models import utcnow
from ..providers.tts_optimization import OptimizationUsage, optimization_unit_key

logger = logging.getLogger(__name__)

_NAME = "speech-preparation.jsonl"
_KEPT = timedelta(days=30)


class FinishedUnits:
    def __init__(self, folder: Path, job_id: str, request_keys: Sequence[str]) -> None:
        self._path = folder / _NAME
        self._job_id = job_id
        self._request_keys = request_keys
        self._start = b""
        self._lines = self._read()

    def _read(self) -> list[dict[str, Any]]:
        lines: list[dict[str, Any]] = []
        with suppress(FileNotFoundError), self._path.open("rb") as file:
            for line in file:
                # The last line is incomplete if the program ended while it wrote, perhaps
                # in the middle of a letter. The next one then starts on a line of its own.
                self._start = b"" if line.endswith(b"\n") else b"\n"
                with suppress(ValueError):
                    lines.append(json.loads(line))
        return lines

    def completed(self) -> dict[str, dict[str, Any]]:
        """The finished units of the present text, as the optimiser takes them back."""
        plans = {
            line["request"]: line
            for line in self._lines
            if line["plan"].get("status") != "safe_fallback"
        }
        return {
            optimization_unit_key([index], stage=0): {
                "original_indices": [index],
                "items": [{"index": index, "text": plans[request]["text"]}],
                # Without its cost, which belongs to the job that paid it.
                "plan": plans[request]["plan"],
            }
            for index, request in enumerate(self._request_keys)
            if request in plans
        }

    def add(self, unit: Mapping[str, Any]) -> None:
        """Keep one unit as soon as it is there."""
        (item,) = unit["items"]
        line = {
            "request": self._request_keys[item["index"]],
            "job_id": self._job_id,
            "text": item["text"],
            "plan": unit["plan"],
            "cost": unit["cost"],
            "response_count": unit["response_count"],
            "usage": unit["usage"],
            "cost_sources": unit["cost_sources"],
        }
        try:
            with self._path.open("ab") as file:
                file.write(self._start + json.dumps(line, ensure_ascii=False).encode() + b"\n")
            self._start = b""
        except OSError:
            # A part of it may be there: the next one starts on a line of its own.
            self._start = b"\n"
            # The plan is still made from it, only an interruption would cost it.
            logger.warning("Could not keep a finished speech unit.", exc_info=True)

    def spent_by_job(self) -> dict[str, OptimizationUsage]:
        """What earlier jobs have paid for these units."""
        spent: dict[str, OptimizationUsage] = {}
        for line in self._lines:
            spent.setdefault(line["job_id"], OptimizationUsage()).merge(
                OptimizationUsage(
                    cost=line["cost"],
                    response_count=line["response_count"],
                    usage=line["usage"],
                    cost_sources=line["cost_sources"],
                )
            )
        return spent

    def forget(self) -> None:
        with suppress(OSError):
            self._path.unlink(missing_ok=True)


def forget_old_units(paths: DataPaths) -> int:
    """The daily pass: preparations that nobody went on with for a month."""
    before = (utcnow() - _KEPT).timestamp()
    old = [path for path in paths.sessions.glob(f"*/{_NAME}") if path.stat().st_mtime < before]
    for path in old:
        path.unlink(missing_ok=True)
    return len(old)
