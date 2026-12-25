"""Pinned inventory data shared by catalogue and parameter projections."""

from __future__ import annotations

import copy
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
    "gradium_phonon_40m_ar_q8_0": (
        "a CC-BY-NC-4.0 checkpoint upstream gates behind access conditions"
    ),
    "gradium_phonon_40m_fi_q8_0": (
        "a CC-BY-NC-4.0 checkpoint upstream gates behind access conditions"
    ),
    "gradium_phonon_40m_fr_q8_0": (
        "a CC-BY-NC-4.0 checkpoint upstream gates behind access conditions"
    ),
    "gradium_phonon_40m_hi_q8_0": (
        "a CC-BY-NC-4.0 checkpoint upstream gates behind access conditions"
    ),
    "gradium_phonon_40m_it_q8_0": (
        "a CC-BY-NC-4.0 checkpoint upstream gates behind access conditions"
    ),
    "gradium_phonon_40m_ja_q8_0": (
        "a CC-BY-NC-4.0 checkpoint upstream gates behind access conditions"
    ),
    "gradium_phonon_40m_ko_q8_0": (
        "a CC-BY-NC-4.0 checkpoint upstream gates behind access conditions"
    ),
    "gradium_phonon_40m_multilingual_q8_0": (
        "a CC-BY-NC-4.0 checkpoint upstream gates behind access conditions"
    ),
    "gradium_phonon_40m_nl_q8_0": (
        "a CC-BY-NC-4.0 checkpoint upstream gates behind access conditions"
    ),
    "gradium_phonon_40m_no_q8_0": (
        "a CC-BY-NC-4.0 checkpoint upstream gates behind access conditions"
    ),
    "gradium_phonon_40m_pl_q8_0": (
        "a CC-BY-NC-4.0 checkpoint upstream gates behind access conditions"
    ),
    "gradium_phonon_40m_sv_q8_0": (
        "a CC-BY-NC-4.0 checkpoint upstream gates behind access conditions"
    ),
    "qwen3_tts_0_6b_customvoice_bf16": (
        "its weights live in a third party's repository"
    ),
    "qwen3_tts_0_6b_customvoice_q8_0": (
        "its weights live in a third party's repository"
    ),
    "yue2_rs_ftw_4_6b_bf16": (
        "a community retrain of YuE 2 whose licence is not established"
    ),
    "yue2_rs_ftw_4_6b_q8_0": (
        "a community retrain of YuE 2 whose licence is not established"
    ),
    "yue2_rs_ftw_4_6b_v2_bf16": (
        "a community retrain of YuE 2 whose licence is not established"
    ),
    "yue2_rs_ftw_4_6b_v2_q8_0": (
        "a community retrain of YuE 2 whose licence is not established"
    ),
}


@lru_cache(maxsize=1)
def inventory() -> dict[str, Any]:
    return json.loads(
        Path(__file__).with_name("audio_cpp_inventory.json").read_text(encoding="utf-8")
    )


def family_metadata(family: str) -> dict[str, Any]:
    family = {"fish_audio_s2": "fish_audio"}.get(family, family)
    found = next((row for row in inventory()["families"] if row["id"] == family), {})
    return copy.deepcopy(found)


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
