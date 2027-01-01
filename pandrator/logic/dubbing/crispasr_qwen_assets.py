"""Pinned, verified Qwen GGUF acquisition for the CrispASR cache."""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote
from urllib.request import urlopen

import pandrator.logic.dubbing.pinned_models as pinned_models


@dataclass(frozen=True)
class PinnedAsset:
    repository: str
    revision: str
    filename: str
    size: int
    sha256: str

    @property
    def url(self) -> str:
        return (
            f"https://huggingface.co/{self.repository}/resolve/{self.revision}/"
            f"{quote(self.filename)}"
        )


ASSETS = {
    "whisper_tiny_language_detector": PinnedAsset(
        "ggerganov/whisper.cpp",
        "5359861c739e955e79d9a303bcbc70fb988958b1",
        "ggml-tiny.bin",
        77691713,
        "be07e048e1e599ad46341c8d2a135645097a538221678b7acdd1b1919c6e1b21",
    ),
    "qwen3_asr_0_6b": PinnedAsset(
        "cstr/qwen3-asr-0.6b-GGUF",
        "f5814fb07a955e84b4474133002cd2bbc747c4b9",
        "qwen3-asr-0.6b-q8_0.gguf",
        1006809760,
        "f547589d5ca582e093b2d3312ad9ff13b609b43d413f972c0e92b823dde70a00",
    ),
    "qwen3_asr_1_7b": PinnedAsset(
        "cstr/qwen3-asr-1.7b-GGUF",
        "dc60551b654abd7ba71ca0c19c3f6ba7e85c9242",
        "qwen3-asr-1.7b-q8_0.gguf",
        2506723200,
        "9851ab996591a2d0cb0efb216002764b509c86bd40c95e613d7b65b8e69c8a6e",
    ),
    "qwen3_forced_aligner": PinnedAsset(
        "cstr/qwen3-forced-aligner-0.6b-GGUF",
        "d75b1dba5954f9ce25a7432ae38dc24813dbbdac",
        "qwen3-forced-aligner-0.6b-q8_0.gguf",
        985594624,
        "539df5dd0fe1721e378ac13bfac9a26b1260dafb62d892c518c1f21244762636",
    ),
}


def cache_path(asset: PinnedAsset, settings: dict[str, Any]) -> Path:
    configured = str(
        settings.get("crispasr_cache_dir") or os.environ.get("CRISPASR_CACHE_DIR") or ""
    ).strip()
    root = Path(configured).expanduser() if configured else Path.home() / ".cache" / "crispasr"
    return root / asset.filename


def _pinned(key: str) -> pinned_models.PinnedModel:
    asset = ASSETS[key]
    return pinned_models.PinnedModel(
        f"Qwen asset {key}", asset.url, asset.size, asset.sha256, with_token=True
    )


def cached_path(
    key: str, settings: dict[str, Any], cancel_event: threading.Event | None = None
) -> Path | None:
    return pinned_models.cached(_pinned(key), cache_path(ASSETS[key], settings), cancel_event)


def ensure_asset(
    key: str,
    settings: dict[str, Any],
    cancel_event: threading.Event | None = None,
    progress: pinned_models.Progress | None = None,
    *,
    opener: Callable[..., Any] = urlopen,
) -> Path:
    """Return the verified GGUF, fetching it first if it is missing."""

    return pinned_models.ensure(
        _pinned(key), cache_path(ASSETS[key], settings), cancel_event, progress, opener=opener
    )
