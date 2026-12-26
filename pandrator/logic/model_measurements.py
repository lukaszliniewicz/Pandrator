"""Figures measured for the audio.cpp models, shipped with Pandrator."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any


@lru_cache(maxsize=1)
def _models() -> dict[str, Any]:
    try:
        payload = json.loads(
            (Path(__file__).parents[1] / "model_measurements.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return {}
    models = payload.get("models") if isinstance(payload, dict) else None
    return models if isinstance(models, dict) else {}


def measured(model_id: str) -> dict[str, Any] | None:
    entry = _models().get(model_id)
    return dict(entry) if isinstance(entry, dict) else None
