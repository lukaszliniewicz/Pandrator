"""Lazy wtpsplit-lite sentence segmentation for preprocessing."""

import logging
import re
import threading
import time
from collections.abc import Callable
from importlib import import_module, metadata
from typing import TYPE_CHECKING, cast

from . import text_pipeline_cache
from .model_acquisition import ModelAcquisitionDenied
from .preparation_control import PreparationStopped, raise_if_stopped
from .sentence_segmenter_assets import (
    SENTENCE_SEGMENTER_DOWNLOAD_BYTES as SENTENCE_SEGMENTER_DOWNLOAD_BYTES,
)
from .sentence_segmenter_assets import (
    SENTENCE_SEGMENTER_FILE_SIZES as SENTENCE_SEGMENTER_FILE_SIZES,
)
from .sentence_segmenter_assets import (
    WTPSPLIT_MODEL as WTPSPLIT_MODEL,
)
from .sentence_segmenter_assets import (
    cached_sentence_segmenter_identity,
    resolve_sentence_segmenter_assets,
)

if TYPE_CHECKING:
    from typing import Any

    from numpy import floating
    from numpy.typing import NDArray  # noqa: F401  (read in a cast string)

WTPSPLIT_THRESHOLD = 0.05
WTPSPLIT_BOUNDARY_THRESHOLD = 0.25
# Every argument of ``SaT.split`` that shapes its answer in ``split_text``;
# the text pipeline cache keys on them.
_SPLIT_OPTIONS = {
    "threshold": WTPSPLIT_THRESHOLD,
    "stride": 128,
    "block_size": 256,
    "weighting": "hat",
    "treat_newline_as_space": True,
}
_PARAGRAPH_BOUNDARY_RE = re.compile(r"\r?\n+")
_SEGMENTER = None
# A failure to load the model is remembered for a minute, not for the life of
# the process: a download that failed, or a cache another process was still
# writing, is tried again by a later text.
_SEGMENTER_FAILED_AT: float | None = None
_RETRY_AFTER_S = 60.0
_SEGMENTER_LOCK = threading.RLock()

# Load ONNX Runtime before SciPy-family native libraries
# to avoid a Windows DLL collision.
try:
    import_module("onnxruntime")
except Exception as exc:
    _ONNX_RUNTIME_IMPORT_ERROR = exc
else:
    _ONNX_RUNTIME_IMPORT_ERROR = None


def _create_segmenter():
    if _ONNX_RUNTIME_IMPORT_ERROR is not None:
        raise RuntimeError(f"ONNX Runtime could not be loaded: {_ONNX_RUNTIME_IMPORT_ERROR}")

    assets = resolve_sentence_segmenter_assets()
    from wtpsplit_lite import SaT

    return SaT(
        assets.model_directory,
        tokenizer_name_or_path=assets.tokenizer_path,
        hub_prefix=None,
        ort_providers=["CPUExecutionProvider"],
    )


def _get_segmenter():
    global _SEGMENTER, _SEGMENTER_FAILED_AT

    with _SEGMENTER_LOCK:
        if _SEGMENTER is not None:
            return _SEGMENTER
        if (
            _SEGMENTER_FAILED_AT is not None
            and time.monotonic() - _SEGMENTER_FAILED_AT < _RETRY_AFTER_S
        ):
            return None

        try:
            _SEGMENTER = _create_segmenter()
        except PreparationStopped:
            raise
        except ModelAcquisitionDenied as exc:
            logging.debug("wtpsplit-lite sentence segmentation is unavailable: %s", exc)
            return None
        except Exception as exc:
            _SEGMENTER_FAILED_AT = time.monotonic()
            logging.warning(
                "wtpsplit-lite sentence segmentation is unavailable "
                "(tried again after a minute): %s",
                exc,
            )
            return None

        _SEGMENTER_FAILED_AT = None
        return _SEGMENTER


class _SegmenterUnavailable(RuntimeError):
    """The model could not be loaded for a paragraph the cache did not hold."""


def _split_paragraph(segmenter, paragraph: str) -> list[str]:
    # Scalar text with default paragraph mode returns flat strings.
    return list(cast(list[str], segmenter.split(paragraph, **_SPLIT_OPTIONS)))


def _cache_identity() -> dict[str, object] | None:
    """What besides the text decides the model's answer; None if not all local."""
    if _ONNX_RUNTIME_IMPORT_ERROR is not None:
        return None
    assets = cached_sentence_segmenter_identity()
    if assets is None:
        return None
    try:
        versions = {
            "wtpsplit_lite": metadata.version("wtpsplit-lite"),
            "onnxruntime": metadata.version("onnxruntime"),
        }
    except metadata.PackageNotFoundError:
        return None
    return {**assets, **versions, "options": _SPLIT_OPTIONS}


def _paragraph_splitter() -> Callable[[str], list[str]] | None:
    cache = text_pipeline_cache.active()
    identity = _cache_identity() if cache is not None else None
    if cache is None or identity is None:
        segmenter = _get_segmenter()
        if segmenter is None:
            return None
        return lambda paragraph: _split_paragraph(segmenter, paragraph)

    digest = text_pipeline_cache.identity_digest("wtpsplit", identity)

    def compute(paragraph: str) -> list[str]:
        segmenter = _get_segmenter()
        if segmenter is None:
            raise _SegmenterUnavailable()
        return _split_paragraph(segmenter, paragraph)

    return lambda paragraph: cache.answer("wtpsplit", digest, paragraph, compute)


def split_text(text: str) -> list[str] | None:
    """Return robust sentence segments, or None when wtpsplit-lite is unavailable."""
    if not text:
        return []

    split = _paragraph_splitter()
    if split is None:
        return None

    segments = []
    try:
        with _SEGMENTER_LOCK:
            for paragraph in _PARAGRAPH_BOUNDARY_RE.split(text):
                if not paragraph.strip():
                    continue
                raise_if_stopped()
                segments.extend(segment.strip() for segment in split(paragraph) if segment.strip())
    except PreparationStopped:
        raise
    except _SegmenterUnavailable:
        return None
    except Exception as exc:
        logging.warning("wtpsplit-lite skipped sentence segmentation: %s", exc)
        return None

    return segments


def predict_boundaries(
    text: str,
    *,
    threshold: float = WTPSPLIT_BOUNDARY_THRESHOLD,
) -> dict[str, object] | None:
    """Return character-level SaT boundary probabilities for timed-text alignment.

    ``split_text`` is intentionally presentation-oriented and discards the
    character offsets Pandrator needs to map linguistic boundaries back onto
    ASR word timestamps.  This companion API preserves those probabilities.
    ``None`` means the optional ONNX runtime is unavailable and lets callers
    use their deterministic punctuation/silence fallback.
    """
    try:
        clean_threshold = max(0.0, min(1.0, float(threshold)))
    except (TypeError, ValueError):
        clean_threshold = WTPSPLIT_BOUNDARY_THRESHOLD

    normalized = str(text or "")
    if not normalized:
        return {
            "threshold": clean_threshold,
            "probabilities": [],
            "boundaries": [],
        }

    segmenter = _get_segmenter()
    if segmenter is None:
        return None

    try:
        with _SEGMENTER_LOCK:
            raw_probabilities = segmenter.predict_proba(
                normalized,
                stride=128,
                block_size=256,
                weighting="hat",
            )
        if isinstance(raw_probabilities, tuple):
            raw_probabilities = raw_probabilities[0]
        # Scalar text with default probability mode yields a floating array.
        flat_probabilities = cast("NDArray[floating[Any]]", raw_probabilities)
        if hasattr(flat_probabilities, "reshape"):
            flat_probabilities = flat_probabilities.reshape(-1)
        probabilities = [float(value) for value in flat_probabilities]
    except Exception as exc:
        logging.warning("wtpsplit-lite skipped boundary prediction: %s", exc)
        return None

    boundaries = [
        {"index": index, "probability": probability}
        for index, probability in enumerate(probabilities)
        if probability > clean_threshold
    ]
    return {
        "threshold": clean_threshold,
        "probabilities": probabilities,
        "boundaries": boundaries,
    }
