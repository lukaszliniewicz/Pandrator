"""Pinned inventory data shared by catalogue and parameter projections."""

from __future__ import annotations

import json
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

# Mirrors the Manager's admission rule for packages the inventory lists but
# Pandrator must not offer; keep the two mappings in step.
CATALOGUE_ONLY_PACKAGES = {
    "chotu_tts_v0_3_f32": (
        "audio.cpp runs it on the CPU backend only, which is one setting for all models"
    ),
    "longcat_audiodit2_nar_3_5b_dmdr_f16": (
        "with audio.cpp 0.9.9 it speaks noise in English, while the Q8 version reads well"
    ),
    "qwen3_tts_0_6b_customvoice_bf16": ("its weights live in a third party's repository"),
    "qwen3_tts_0_6b_customvoice_q8_0": ("its weights live in a third party's repository"),
    "yue2_rs_ftw_4_6b_bf16": "its makers replaced it with version 2, which is offered",
    "yue2_rs_ftw_4_6b_q8_0": "its makers replaced it with version 2, which is offered",
}


@lru_cache(maxsize=1)
def inventory() -> dict[str, Any]:
    return json.loads(
        Path(__file__).with_name("audio_cpp_inventory.json").read_text(encoding="utf-8")
    )


@lru_cache(maxsize=1)
def _families_by_id() -> dict[str, dict[str, Any]]:
    return {row["id"]: row for row in inventory()["families"]}


def family_metadata(family: str) -> dict[str, Any]:
    """Return the shared pinned family record; callers must not mutate it."""
    family = {"fish_audio_s2": "fish_audio"}.get(family, family)
    return _families_by_id().get(family, {})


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
    request_options = (family_metadata(family).get("options") or {}).get("request") or []
    return any(
        isinstance(option, Mapping) and option.get("name") == "reference_text"
        for option in request_options
    )
