"""Pinned inventory data shared by catalogue and parameter projections."""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any


@lru_cache(maxsize=1)
def inventory() -> dict[str, Any]:
    return json.loads(
        Path(__file__).with_name("audio_cpp_inventory.json").read_text(encoding="utf-8")
    )


def _raw_family_metadata(family: str) -> dict[str, Any]:
    family = {"fish_audio_s2": "fish_audio"}.get(family, family)
    return next((row for row in inventory()["families"] if row["id"] == family), {})


def family_metadata(family: str) -> dict[str, Any]:
    return copy.deepcopy(_raw_family_metadata(family))


def family_takes_reference_text(family: str) -> bool:
    """Whether the pinned audio.cpp spec lets this family read a reference transcript.

    The server hands a top-level reference_text to the model as a request
    option. On a 0.9.6 server Sopro, Irodori, KugelAudio, Confucius4, ZONOS3
    and PocketTTS Small rejected it as unknown, and Chatterbox and IndexTTS2
    ignored it, so it goes only to families whose spec lists the option.
    VoxCPM2 is the exception: its spec omits the option, but its
    ultimate_clone mode reads the transcript from it.
    """
    if family == "voxcpm2":
        return True
    request_options = (_raw_family_metadata(family).get("options") or {}).get("request") or []
    return any(
        isinstance(option, Mapping) and option.get("name") == "reference_text"
        for option in request_options
    )
