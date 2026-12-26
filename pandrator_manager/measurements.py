"""Figures measured for the speech models, shipped with this Manager."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any


@lru_cache(maxsize=1)
def _load() -> dict[str, Any]:
    try:
        payload = json.loads(
            Path(__file__).with_name("model_measurements.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def header() -> dict[str, Any] | None:
    """On what the figures were measured, or None without a measurement file."""

    payload = _load()
    fields = ("measured_on", "graphics_card", "processor", "runtime")
    return {key: payload.get(key) for key in fields} if payload else None


def for_model(model_id: str) -> dict[str, Any] | None:
    entry = (_load().get("models") or {}).get(model_id)
    return dict(entry) if isinstance(entry, dict) else None
