"""Caption-authoritative CTC alignment for media-edit transcripts.

This module deliberately keeps the alignment contract independent from the web
worker.  The worker supplies a normalized WAV and the CrispASR executable; the
pure helpers below are also useful for validating evidence produced by a test
double or another compatible runtime.
"""

from __future__ import annotations

import json
import logging
import math
import subprocess
import tempfile
import threading
import wave
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from statistics import median
from typing import Any

from ..cancellable_process import ProcessCancelled
from ..media_edit import MediaCue, MediaWord
from . import crispasr, qwen_alignment
from .word_letters import letters, parts_of_words, spoken_words

logger = logging.getLogger(__name__)


class CaptionAlignmentError(RuntimeError):
    """Raised when a required CTC/VAD evidence step cannot be trusted."""


# What ends one run of the aligner, but not the others.
_RUN_FAILURES = (
    CaptionAlignmentError,
    crispasr.CrispASRError,
    qwen_alignment.QwenAlignmentError,
    OSError,
    ValueError,
    TypeError,
    subprocess.CalledProcessError,
)


@dataclass(frozen=True)
class SpeechSpan:
    start_ms: int
    end_ms: int

    def __post_init__(self) -> None:
        if self.start_ms < 0 or self.end_ms <= self.start_ms:
            raise ValueError("Speech spans must be positive half-open intervals")


@dataclass(frozen=True)
class AlignmentBatch:
    index: int
    cues: tuple[MediaCue, ...]
    start_ms: int
    end_ms: int
    target_cue_id: str

    @property
    def token_count(self) -> int:
        return sum(len(token_surfaces(cue.text)) for cue in self.cues)


@dataclass(frozen=True)
class AlignmentWindow:
    """Neighbouring captions that are aligned in one run."""

    targets: tuple[MediaCue, ...]
    # The caption after them, which keeps the last target from taking the silence behind it.
    context: tuple[MediaCue, ...]
    start_ms: int
    end_ms: int

    @property
    def cues(self) -> tuple[MediaCue, ...]:
        return (*self.targets, *self.context)


@dataclass
class AlignmentDiagnostics:
    method: str = "ctc_cue_alignment"
    request_strategy: str = "windows_then_independent_targets"
    endpoint_strategy: str = "ctc_onsets_with_shifted_caption_duration_cap"
    timing_quality_basis: str = "vad_midpoint_support_and_temporal_checks"
    ctc_request_count: int = 0
    model_session_count: int = 0
    first_pass_batch_count: int = 0
    windowed_cue_count: int = 0
    overlap_cluster_count: int = 0
    oversized_cue_count: int = 0
    failed_cue_ids: dict[str, list[str]] = field(default_factory=dict)
    outside_media_count: int = 0
    cue_count: int = 0
    word_count: int = 0
    accepted_cue_count: int = 0
    accepted_token_count: int = 0
    all_token_count: int = 0
    eligible_token_count: int = 0
    eligible_alignment_coverage: float = 0.0
    alignment_coverage: float = 0.0
    alignment_confidence: float = 0.0
    vad_enabled: bool = False
    vad_engine: str = "crispasr"
    vad_model: str = ""
    vad_options: dict[str, Any] = field(default_factory=dict)
    ctc_engine: str = "crispasr"
    ctc_model: str = "auto"
    ctc_options: dict[str, Any] = field(default_factory=dict)
    fallback_triggered: bool = False
    fallback_engine: str = ""
    fallback_filled_cue_count: int = 0
    fallback_filled_token_count: int = 0
    resolved_language: str = "auto"
    language_resolution: dict[str, Any] = field(default_factory=dict)
    source_timing_offsets: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "alignment_method": self.method,
            "alignment_request_strategy": self.request_strategy,
            "alignment_endpoint_strategy": self.endpoint_strategy,
            "timing_quality_basis": self.timing_quality_basis,
            "ctc_request_count": self.ctc_request_count,
            "model_session_count": self.model_session_count,
            "alignment_engine": self.ctc_engine,
            "alignment_model": self.ctc_model,
            "first_pass_batch_count": self.first_pass_batch_count,
            "windowed_cue_count": self.windowed_cue_count,
            "overlap_cluster_count": self.overlap_cluster_count,
            "oversized_cue_count": self.oversized_cue_count,
            "failed_cue_ids": {key: list(value) for key, value in self.failed_cue_ids.items()},
            "final_rejected_cue_count": len(self.failed_cue_ids),
            "final_rejected_cue_ids": list(self.failed_cue_ids),
            "outside_media_count": self.outside_media_count,
            "cue_count": self.cue_count,
            "word_count": self.word_count,
            "accepted_cue_count": self.accepted_cue_count,
            "accepted_token_count": self.accepted_token_count,
            "all_token_count": self.all_token_count,
            "eligible_token_count": self.eligible_token_count,
            "alignment_coverage": self.alignment_coverage,
            "eligible_alignment_coverage": self.eligible_alignment_coverage,
            "alignment_confidence": self.alignment_confidence,
            "confidence_is_timing_quality": True,
            "vad_enabled": self.vad_enabled,
            "vad_engine": self.vad_engine,
            "vad_model": self.vad_model,
            "vad_options": dict(self.vad_options),
            "ctc_engine": self.ctc_engine,
            "ctc_model": self.ctc_model,
            "ctc_options": dict(self.ctc_options),
            "fallback_triggered": self.fallback_triggered,
            "fallback_engine": self.fallback_engine,
            "fallback_filled_cue_count": self.fallback_filled_cue_count,
            "fallback_filled_token_count": self.fallback_filled_token_count,
            "resolved_language": self.resolved_language,
            "language_resolution": deepcopy(self.language_resolution),
            "source_timing_offsets": deepcopy(self.source_timing_offsets),
        }


def build_source_timing_offsets(
    original_cues: Sequence[MediaCue], final_cues: Sequence[MediaCue]
) -> dict[str, Any]:
    """Summarize accepted cue boundary shifts from their source timings."""

    original_by_id: dict[str, tuple[int, MediaCue]] = {}
    for ordinal, cue in enumerate(original_cues):
        original_by_id.setdefault(cue.id, (ordinal, cue))

    start_deltas: list[int] = []
    end_deltas: list[int] = []
    outlier_records: list[tuple[int, int, dict[str, Any]]] = []
    rejected_cue_count = 0
    outlier_threshold_ms = 2000

    for cue in final_cues:
        if not cue.words:
            rejected_cue_count += 1
            continue
        ordinal, source = original_by_id[cue.id]
        start_delta_ms = cue.start_ms - source.start_ms
        end_delta_ms = cue.end_ms - source.end_ms
        start_deltas.append(start_delta_ms)
        end_deltas.append(end_delta_ms)
        maximum_absolute_delta_ms = max(abs(start_delta_ms), abs(end_delta_ms))
        if maximum_absolute_delta_ms > outlier_threshold_ms:
            outlier_records.append(
                (
                    -maximum_absolute_delta_ms,
                    ordinal,
                    {
                        "cue_id": cue.id,
                        "source_start_ms": source.start_ms,
                        "source_end_ms": source.end_ms,
                        "aligned_start_ms": cue.start_ms,
                        "aligned_end_ms": cue.end_ms,
                        "start_delta_ms": start_delta_ms,
                        "end_delta_ms": end_delta_ms,
                    },
                )
            )

    boundary_summaries: dict[str, dict[str, int | float | None]] = {}
    for boundary, deltas in (("start", start_deltas), ("end", end_deltas)):
        if not deltas:
            boundary_summaries[boundary] = {
                "min_delta_ms": None,
                "max_delta_ms": None,
                "median_delta_ms": None,
                "p95_absolute_delta_ms": None,
                "maximum_absolute_delta_ms": None,
            }
            continue
        absolute_deltas = sorted(abs(delta) for delta in deltas)
        p95_index = math.ceil(0.95 * len(absolute_deltas)) - 1
        boundary_summaries[boundary] = {
            "min_delta_ms": min(deltas),
            "max_delta_ms": max(deltas),
            "median_delta_ms": median(deltas),
            "p95_absolute_delta_ms": absolute_deltas[p95_index],
            "maximum_absolute_delta_ms": absolute_deltas[-1],
        }

    outlier_records.sort(key=lambda record: (record[0], record[1]))
    all_outliers = [record[2] for record in outlier_records]
    return {
        "version": 1,
        "units": "milliseconds",
        "semantics": "aligned boundary minus original caption boundary; accepted cues only",
        "outlier_threshold_ms": outlier_threshold_ms,
        "start": boundary_summaries["start"],
        "end": boundary_summaries["end"],
        "rejected_cue_count": rejected_cue_count,
        "outlier_cue_count": len(all_outliers),
        "outliers_truncated": len(all_outliers) > 20,
        "outliers": all_outliers[:20],
    }


@dataclass(frozen=True)
class CaptionAlignmentResult:
    cues: tuple[MediaCue, ...]
    diagnostics: AlignmentDiagnostics
    duration_ms: int
    normalized_wav_path: str
    vad_path: str | None = None
    diagnostics_path: str | None = None

    @property
    def resolved_language(self) -> str:
        return self.diagnostics.resolved_language

    @property
    def language_resolution(self) -> dict[str, Any]:
        return deepcopy(self.diagnostics.language_resolution)

    @property
    def metrics(self) -> dict[str, Any]:
        return self.diagnostics.as_dict()


def _number(value: Any, *, name: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{name} must be numeric") from error
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    return result


def _bounded_float(value: Any, default: float, low: float, high: float) -> float:
    try:
        result = _number(value, name="setting")
    except ValueError:
        result = default
    return max(low, min(high, result))


def _bounded_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError):
        result = default
    return max(low, min(high, result))


def normalize_alignment_settings(settings: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize the alignment boundary without rejecting old run snapshots."""

    raw = dict(settings or {})
    method = str(raw.get("caption_alignment_method") or "ctc").strip().lower()
    if method not in {"ctc", "ctc_asr_fallback", "asr"}:
        method = "ctc"
    return {
        **raw,
        "caption_alignment_method": method,
        "caption_alignment_ctc_model": str(raw.get("caption_alignment_ctc_model") or "auto").strip()
        or "auto",
        "caption_alignment_padding_ms": _bounded_int(
            raw.get("caption_alignment_padding_ms"), 2000, 250, 5000
        ),
        "caption_alignment_batch_seconds": _bounded_int(
            raw.get("caption_alignment_batch_seconds"), 30, 5, 60
        ),
        "caption_alignment_min_confidence": _bounded_float(
            raw.get("caption_alignment_min_confidence"), 0.5, 0.5, 1.0
        ),
        "caption_alignment_fallback_coverage": _bounded_float(
            raw.get("caption_alignment_fallback_coverage"), 0.9, 0.0, 1.0
        ),
    }


def token_surfaces(text: str) -> tuple[str, ...]:
    """Return exact non-empty caption token surfaces."""

    return tuple(token for token in str(text or "").split() if token.strip())


def token_key(token: str) -> str:
    import unicodedata

    return "".join(
        character
        for character in unicodedata.normalize("NFKC", str(token)).casefold()
        if character.isalnum()
    )


def validate_normalized_wav(path: str | Path) -> int:
    """Validate the exact audio contract and return duration in milliseconds."""

    try:
        with wave.open(str(path), "rb") as source:
            params = source.getparams()
            if (
                params.nchannels != 1
                or params.sampwidth != 2
                or params.framerate != 16000
                or params.comptype != "NONE"
                or params.nframes <= 0
            ):
                raise CaptionAlignmentError(
                    "Caption alignment requires mono 16-bit 16 kHz PCM WAV audio."
                )
            return max(1, round(params.nframes * 1000 / params.framerate))
    except (OSError, wave.Error) as error:
        raise CaptionAlignmentError(f"Invalid normalized WAV: {path}") from error


def build_overlap_clusters(
    cues: Sequence[MediaCue], duration_ms: int
) -> tuple[tuple[tuple[MediaCue, ...], ...], tuple[MediaCue, ...]]:
    """Group strict temporal overlaps while retaining source cue ordering."""

    if duration_ms <= 0:
        raise ValueError("duration_ms must be positive")
    eligible: list[tuple[int, MediaCue]] = []
    outside: list[MediaCue] = []
    for index, cue in enumerate(cues):
        if cue.start_ms >= duration_ms:
            outside.append(cue)
        else:
            eligible.append((index, cue))
    chronological = sorted(eligible, key=lambda item: (item[1].start_ms, item[0]))
    clusters: list[list[tuple[int, MediaCue]]] = []
    running_end = -1
    for item in chronological:
        cue = item[1]
        if not clusters or cue.start_ms >= running_end:
            clusters.append([item])
            running_end = cue.end_ms
        else:
            clusters[-1].append(item)
            running_end = max(running_end, cue.end_ms)
    result = tuple(
        tuple(cue for _index, cue in sorted(cluster, key=lambda item: item[0]))
        for cluster in clusters
    )
    return result, tuple(outside)


def build_alignment_batches(
    clusters: Sequence[Sequence[MediaCue]],
    *,
    duration_ms: int,
    padding_ms: int = 2000,
    batch_seconds: int = 30,
    token_budget: int = 160,
) -> tuple[AlignmentBatch, ...]:
    """Plan one bounded, independently evaluated request per caption cue.

    ``AlignmentBatch`` and this helper's public name are retained for artifact
    and integration compatibility.  A request includes the target's overlap
    cluster and as much of the next cluster as fits.  That local reference
    context prevents a short target from becoming an ambiguous terminal CTC
    token, while only the named target result is retained.  A bad target can
    therefore never invalidate its neighbours' independently evaluated runs.
    """

    if padding_ms < 0 or batch_seconds <= 0 or token_budget <= 0:
        raise ValueError("invalid batch bounds")
    batches: list[AlignmentBatch] = []

    def fits(selected: Sequence[MediaCue]) -> bool:
        if not selected:
            return False
        start_ms = max(0, min(cue.start_ms for cue in selected) - padding_ms)
        end_ms = min(duration_ms, max(cue.end_ms for cue in selected) + padding_ms)
        return (
            end_ms > start_ms
            and end_ms - start_ms <= batch_seconds * 1000
            and sum(len(token_surfaces(cue.text)) for cue in selected) <= token_budget
        )

    normalized_clusters = tuple(tuple(cluster) for cluster in clusters if cluster)
    for cluster_index, cluster in enumerate(normalized_clusters):
        for target in cluster:
            if not fits((target,)):
                continue
            selected = list(cluster) if fits(cluster) else [target]
            if cluster_index + 1 < len(normalized_clusters):
                for context_cue in normalized_clusters[cluster_index + 1]:
                    candidate = (*selected, context_cue)
                    if not fits(candidate):
                        break
                    selected.append(context_cue)
            start_ms = max(0, min(cue.start_ms for cue in selected) - padding_ms)
            end_ms = min(
                duration_ms,
                max(cue.end_ms for cue in selected) + padding_ms,
            )
            if target.id not in {cue.id for cue in selected} or not fits(selected):
                continue
            batches.append(
                AlignmentBatch(
                    len(batches) + 1,
                    tuple(selected),
                    start_ms,
                    end_ms,
                    target.id,
                )
            )
    return tuple(batches)


def build_alignment_windows(
    clusters: Sequence[Sequence[MediaCue]],
    *,
    singles: Mapping[str, AlignmentBatch],
    duration_ms: int,
    padding_ms: int = 2000,
    batch_seconds: int = 30,
    window_seconds: int = 60,
    token_budget: int = 320,
) -> tuple[AlignmentWindow, ...]:
    """Put captions together that one run can align, in their order.

    Nearly all the time of a run goes into loading the model. Captions that overlap stay
    together. Only captions with a request of their own in ``singles`` are taken, so each
    of them can still be aligned alone.
    """

    windows: list[AlignmentWindow] = []
    selected: list[Sequence[MediaCue]] = []

    def close(following: Sequence[MediaCue] = ()) -> None:
        targets = tuple(cue for cluster in selected for cue in cluster)
        last = selected[-1] if selected else ()
        selected.clear()
        if len(targets) < 2:
            return
        context = tuple(following[:1])
        reach = max((cue.end_ms for cue in context), default=0) + 2 * padding_ms
        if reach - min(cue.start_ms for cue in last) > batch_seconds * 1000:
            context = ()
        windows.append(
            AlignmentWindow(
                targets,
                context,
                max(0, min(cue.start_ms for cue in targets) - padding_ms),
                min(duration_ms, max(cue.end_ms for cue in (*targets, *context)) + padding_ms),
            )
        )

    def fits(candidate: Sequence[MediaCue]) -> bool:
        cues = [cue for cluster in (*selected, candidate) for cue in cluster]
        return (
            max(cue.end_ms for cue in cues) - min(cue.start_ms for cue in cues)
            <= window_seconds * 1000
            and sum(len(token_surfaces(cue.text)) for cue in cues) <= token_budget
        )

    for cluster in clusters:
        if any(cue.id not in singles for cue in cluster):
            close()
            continue
        if selected and not fits(cluster):
            close(cluster)
        if fits(cluster):
            selected.append(cluster)
    close()
    return tuple(windows)


def _span_from_vad_item(item: dict[str, Any], sample_rate: int) -> SpeechSpan:
    if "start_sample" in item or "end_sample" in item or "start_sample_index" in item:
        start = _number(
            item.get("start_sample", item.get("start_sample_index")),
            name="start_sample",
        )
        end = _number(
            item.get("end_sample", item.get("end_sample_index")),
            name="end_sample",
        )
        start_ms = round(start * 1000 / sample_rate)
        end_ms = round(end * 1000 / sample_rate)
    elif (
        "start_centis" in item
        or "end_centis" in item
        or "start_centisecond" in item
        or "t0_cs" in item
        or "t1_cs" in item
    ):
        start_ms = round(
            _number(
                item.get(
                    "start_centis",
                    item.get("start_centisecond", item.get("t0_cs")),
                ),
                name="start_centis",
            )
            * 10
        )
        end_ms = round(
            _number(
                item.get(
                    "end_centis",
                    item.get("end_centisecond", item.get("t1_cs")),
                ),
                name="end_centis",
            )
            * 10
        )
    elif "start" in item or "end" in item:
        # CrispASR's raw export has used both sample indices and centiseconds
        # across releases; an explicit unit is preferred, otherwise default to
        # sample indices because the export is a 16 kHz signal.
        unit = str(item.get("unit") or item.get("time_unit") or "samples").lower()
        start_value = _number(item.get("start"), name="start")
        end_value = _number(item.get("end"), name="end")
        if unit in {"cs", "centisecond", "centiseconds", "10ms"}:
            start_ms, end_ms = round(start_value * 10), round(end_value * 10)
        elif unit in {"ms", "millisecond", "milliseconds"}:
            start_ms, end_ms = round(start_value), round(end_value)
        else:
            start_ms = round(start_value * 1000 / sample_rate)
            end_ms = round(end_value * 1000 / sample_rate)
    else:
        raise CaptionAlignmentError("VAD segment has no supported offsets")
    return SpeechSpan(start_ms, end_ms)


def parse_vad_export(
    payload_or_path: dict[str, Any] | list[Any] | str | Path,
    *,
    duration_ms: int,
) -> tuple[SpeechSpan, ...]:
    """Parse and validate CrispASR VAD raw schema version 1."""

    if isinstance(payload_or_path, (str, Path)):
        try:
            payload = json.loads(Path(payload_or_path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise CaptionAlignmentError("CrispASR VAD export is not valid JSON") from error
    else:
        payload = payload_or_path
    if not isinstance(payload, dict):
        raise CaptionAlignmentError("CrispASR VAD export must be an object")
    # CrispASR's raw export is nested so it can coexist with command
    # metadata.  Requiring this wrapper prevents ambiguous evidence from
    # being treated as a valid speech map.
    raw_vad = payload.get("crispasr_vad")
    if not isinstance(raw_vad, dict):
        raise CaptionAlignmentError("CrispASR VAD export has no crispasr_vad object")
    schema = raw_vad.get("version")
    if schema != 1 or raw_vad.get("kind") != "vad_segments":
        raise CaptionAlignmentError("Unsupported CrispASR VAD schema")
    sample_rate = raw_vad.get("sample_rate")
    if sample_rate is None:
        raise CaptionAlignmentError("CrispASR VAD sample rate is invalid")
    try:
        sample_rate = int(sample_rate)
    except (TypeError, ValueError) as error:
        raise CaptionAlignmentError("CrispASR VAD sample rate is invalid") from error
    if sample_rate != 16000:
        raise CaptionAlignmentError("CrispASR VAD export must use 16 kHz")
    raw_segments = raw_vad.get("slices")
    if not isinstance(raw_segments, list):
        raise CaptionAlignmentError("CrispASR VAD export has no slices array")
    num_slices = raw_vad.get("num_slices")
    if num_slices is not None:
        try:
            if int(num_slices) != len(raw_segments):
                raise CaptionAlignmentError("CrispASR VAD slice count is inconsistent")
        except (TypeError, ValueError) as error:
            raise CaptionAlignmentError("CrispASR VAD slice count is invalid") from error
    spans: list[SpeechSpan] = []
    for item in raw_segments:
        if not isinstance(item, dict):
            raise CaptionAlignmentError("CrispASR VAD segment is malformed")
        try:
            span = _span_from_vad_item(item, sample_rate)
        except (TypeError, ValueError) as error:
            raise CaptionAlignmentError("CrispASR VAD segment offsets are invalid") from error
        if span.start_ms >= duration_ms:
            continue
        spans.append(SpeechSpan(span.start_ms, min(duration_ms, span.end_ms)))
    spans.sort(key=lambda span: (span.start_ms, span.end_ms))
    merged: list[SpeechSpan] = []
    for span in spans:
        if merged and span.start_ms <= merged[-1].end_ms:
            merged[-1] = SpeechSpan(merged[-1].start_ms, max(merged[-1].end_ms, span.end_ms))
        else:
            merged.append(span)
    return tuple(merged)


def _midpoint_supported(
    midpoint: float, vad: Sequence[SpeechSpan], tolerance_ms: int = 120
) -> bool:
    return any(
        span.start_ms - tolerance_ms <= midpoint <= span.end_ms + tolerance_ms for span in vad
    )


def parse_ctc_words(payload_or_path: Any, *, ordered: bool = True) -> tuple[dict[str, Any], ...]:
    """Read the aligner's words. Without ``ordered`` impossible times are left to each cue's check."""

    if isinstance(payload_or_path, (str, Path)):
        try:
            payload = json.loads(Path(payload_or_path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise CaptionAlignmentError("CTC alignment output is not valid JSON") from error
    else:
        payload = payload_or_path
    if isinstance(payload, dict):
        payload = payload.get("words", payload.get("transcription"))
    if not isinstance(payload, list):
        raise CaptionAlignmentError("CTC alignment output must be a word array")
    words: list[dict[str, Any]] = []
    previous_start = -1.0
    for raw in payload:
        if not isinstance(raw, dict):
            raise CaptionAlignmentError("CTC output contains a malformed word")
        if "word" not in raw or not isinstance(raw.get("word"), str):
            raise CaptionAlignmentError("CTC output word is missing its word surface")
        text = raw["word"].strip()
        if not text:
            raise CaptionAlignmentError("CTC output contains an empty word")
        try:
            start = _number(raw.get("start"), name="word.start")
            end = _number(raw.get("end"), name="word.end")
        except (TypeError, ValueError) as error:
            raise CaptionAlignmentError("CTC word timestamps are invalid") from error
        if ordered and (start < 0 or end <= start or start <= previous_start):
            raise CaptionAlignmentError("CTC word timestamps are not monotonic")
        words.append({"word": text, "start": start, "end": end})
        previous_start = start
    return tuple(words)


def _reject(cue: MediaCue, reason: str) -> tuple[MediaCue, str]:
    return replace(cue, words=(), timing_confidence=0.0, timing_source="caption"), reason


def validate_cue_words(
    cue: MediaCue,
    words: Sequence[dict[str, Any] | MediaWord],
    *,
    padding_ms: int,
    vad_spans: Sequence[SpeechSpan] = (),
    vad_enabled: bool = False,
    min_confidence: float = 0.5,
    duration_ms: int | None = None,
    qwen_units: bool = False,
) -> tuple[MediaCue, str | None, float]:
    """Validate one cue and assign authoritative surfaces and timing quality."""

    if qwen_units:
        qwen_words: tuple[dict[str, Any], ...] = tuple(
            {
                "word": raw.text,
                "start": raw.start_ms / 1000,
                "end": raw.end_ms / 1000,
            }
            if isinstance(raw, MediaWord)
            else raw
            for raw in words
        )
        try:
            words = qwen_alignment.restore_surfaces(cue.text, qwen_words)
        except qwen_alignment.QwenAlignmentError:
            return (
                replace(cue, words=(), timing_confidence=0.0, timing_source="caption"),
                "wrong_surface",
                0.0,
            )
        surfaces = tuple(word["word"] for word in words)
    else:
        surfaces = spoken_words(cue.text)
    if len(words) != len(surfaces):
        return (
            replace(cue, words=(), timing_confidence=0.0, timing_source="caption"),
            "wrong_count",
            0.0,
        )
    local_start, local_end = max(0, cue.start_ms - padding_ms), cue.end_ms + padding_ms
    if duration_ms is not None:
        local_end = min(local_end, duration_ms)
    parsed: list[MediaWord] = []
    for index, raw in enumerate(words):
        try:
            if isinstance(raw, MediaWord):
                start_ms, end_ms, observed = raw.start_ms, raw.end_ms, raw.text
            else:
                start_ms = round(_number(raw.get("start"), name="word.start") * 1000)
                end_ms = round(_number(raw.get("end"), name="word.end") * 1000)
                observed = str(raw.get("word", raw.get("text", ""))).strip()
            if not observed:
                return (
                    replace(cue, words=(), timing_confidence=0.0, timing_source="caption"),
                    "empty_word",
                    0.0,
                )
            if token_key(observed) != token_key(surfaces[index]):
                return (
                    replace(cue, words=(), timing_confidence=0.0, timing_source="caption"),
                    "wrong_surface",
                    0.0,
                )
            if end_ms <= start_ms:
                return (
                    replace(cue, words=(), timing_confidence=0.0, timing_source="caption"),
                    "nonmonotonic",
                    0.0,
                )
        except (AttributeError, TypeError, ValueError):
            return (
                replace(cue, words=(), timing_confidence=0.0, timing_source="caption"),
                "malformed_word",
                0.0,
            )
        parsed.append(MediaWord(surfaces[index], start_ms, end_ms))
    if not parsed:
        return (
            replace(cue, words=(), timing_confidence=0.0, timing_source="caption"),
            "no_words",
            0.0,
        )

    # Canary's word-granularity CTC path assigns terminal blank frames to the
    # final reference token.  With an isolated target that can stretch its
    # last word through the following silence or all the way to the clip edge.
    # Preserve every acoustic onset, but cap that terminal tail by the Zoom
    # cue duration translated by the observed first-word onset shift.
    terminal_tail_is_pathological = (
        parsed[-1].end_ms > local_end or parsed[-1].end_ms - parsed[-1].start_ms > 2500
    )
    aligned_duration_cap = cue.end_ms + (parsed[0].start_ms - cue.start_ms)
    if (
        not qwen_units
        and terminal_tail_is_pathological
        and parsed[-1].end_ms > aligned_duration_cap
    ):
        if aligned_duration_cap <= parsed[-1].start_ms:
            return (
                replace(cue, words=(), timing_confidence=0.0, timing_source="caption"),
                "caption_duration_conflict",
                0.0,
            )
        parsed[-1] = replace(parsed[-1], end_ms=aligned_duration_cap)

    previous_start = -1
    previous_end = -1
    for word in parsed:
        if word.start_ms < local_start or word.end_ms > local_end:
            return (
                replace(cue, words=(), timing_confidence=0.0, timing_source="caption"),
                "out_of_window",
                0.0,
            )
        if word.end_ms - word.start_ms > 2500:
            return (
                replace(cue, words=(), timing_confidence=0.0, timing_source="caption"),
                "overlong_word",
                0.0,
            )
        if word.start_ms <= previous_start or word.end_ms <= previous_end:
            return (
                replace(cue, words=(), timing_confidence=0.0, timing_source="caption"),
                "nonmonotonic",
                0.0,
            )
        previous_start = word.start_ms
        previous_end = word.end_ms
    if vad_enabled:
        support = sum(
            _midpoint_supported((word.start_ms + word.end_ms) / 2, vad_spans) for word in parsed
        ) / len(parsed)
        if support < 0.5:
            return (
                replace(cue, words=(), timing_confidence=0.0, timing_source="caption"),
                "inadequate_speech_support",
                support,
            )
        quality = support
    else:
        # No VAD is evidence, not permission to call timing a probability.
        quality = 0.75
    if quality < min_confidence:
        return (
            replace(cue, words=(), timing_confidence=0.0, timing_source="caption"),
            "below_min_confidence",
            quality,
        )
    accepted = replace(
        cue,
        start_ms=parsed[0].start_ms,
        end_ms=parsed[-1].end_ms,
        words=tuple(replace(word, confidence=quality) for word in parsed),
        timing_confidence=quality,
        timing_source="qwen3_alignment" if qwen_units else "ctc_alignment",
    )
    return accepted, None, quality


def _record_failure(diagnostics: AlignmentDiagnostics, cue_id: str, reason: str) -> None:
    reasons = diagnostics.failed_cue_ids.setdefault(cue_id, [])
    if reason not in reasons:
        reasons.append(reason)


def _said_within(words: Sequence[str], other: Sequence[str]) -> bool:
    """Whether ``words`` stand, one after the other, in ``other``."""

    size = len(words)
    return any(list(other[at : at + size]) == list(words) for at in range(len(other) - size + 1))


def map_ctc_words_to_cues(
    cues: Sequence[MediaCue],
    raw_words: Sequence[dict[str, Any]],
    *,
    clip_start_ms: int,
    padding_ms: int,
    vad_spans: Sequence[SpeechSpan],
    vad_enabled: bool,
    min_confidence: float,
    duration_ms: int | None = None,
    failure_reasons: dict[str, str] | None = None,
    qwen_units: bool = False,
) -> tuple[MediaCue, ...]:
    """Give each cue the aligner's times of its words, found by their letters."""

    def timed(word: str, parts: Sequence[dict[str, Any]]) -> dict[str, Any]:
        return {
            "word": word,
            "start": float(parts[0]["start"]) + clip_start_ms / 1000.0,
            "end": float(parts[-1]["end"]) + clip_start_ms / 1000.0,
        }

    segments: list[list[dict[str, Any]] | None] = []
    if qwen_units:
        cursor = 0
        for cue in cues:
            expected, observed, first = token_key(cue.text), "", cursor
            while cursor < len(raw_words) and len(observed) < len(expected):
                observed += token_key(raw_words[cursor]["word"])
                cursor += 1
                if not expected.startswith(observed):
                    raise CaptionAlignmentError(
                        "Qwen units crossed a caption boundary or changed its text"
                    )
            if observed != expected:
                raise CaptionAlignmentError("Qwen output omitted caption content")
            segments.append([timed(raw["word"], [raw]) for raw in raw_words[first:cursor]])
        if cursor != len(raw_words):
            raise CaptionAlignmentError("CTC output word count does not match caption tokens")
    else:
        words = [spoken_words(cue.text) for cue in cues]
        parts = iter(
            parts_of_words(
                [word for own in words for word in own], [raw["word"] for raw in raw_words]
            )
        )
        for own in words:
            spans = [(word, next(parts)) for word in own]
            segments.append(
                None
                if any(span is None for _word, span in spans)
                else [timed(word, raw_words[slice(*span)]) for word, span in spans if span]
            )
        # Words heard for one caption may be those of another that says the
        # same about then and went without: which one was heard is not known.
        spelt = [[letters(word) for word in own] for own in words]
        lost = [
            (own, cue.start_ms - padding_ms, cue.end_ms + padding_ms)
            for own, cue, segment in zip(spelt, cues, segments, strict=True)
            if segment is None
        ]
        segments = [
            None
            if segment
            and any(
                segment[0]["start"] * 1000 < until
                and segment[-1]["end"] * 1000 > since
                and _said_within(own, other)
                for other, since, until in lost
            )
            else segment
            for own, segment in zip(spelt, segments, strict=True)
        ]

    output: list[MediaCue] = []
    for cue, segment in zip(cues, segments, strict=True):
        if segment is None:
            accepted, reason = _reject(cue, "wrong_surface")
        else:
            accepted, reason, _quality = validate_cue_words(
                cue,
                segment,
                padding_ms=padding_ms,
                vad_spans=vad_spans,
                vad_enabled=vad_enabled,
                min_confidence=min_confidence,
                duration_ms=duration_ms,
                qwen_units=qwen_units,
            )
        if reason and failure_reasons is not None:
            failure_reasons[cue.id] = reason
        output.append(accepted)
    return tuple(output)


def _write_wave_clip(source: Path, target: Path, start_ms: int, end_ms: int) -> None:
    with wave.open(str(source), "rb") as original:
        params = original.getparams()
        if params.nchannels != 1 or params.sampwidth != 2 or params.framerate != 16000:
            raise CaptionAlignmentError("CTC clip source is not normalized WAV")
        start_frame = max(0, round(start_ms * params.framerate / 1000))
        end_frame = min(params.nframes, round(end_ms * params.framerate / 1000))
        original.setpos(start_frame)
        frames = original.readframes(max(0, end_frame - start_frame))
    with wave.open(str(target), "wb") as clip:
        clip.setparams(params)
        clip.writeframes(frames)


def align_caption_cues(
    normalized_wav: str | Path,
    cues: Sequence[MediaCue],
    settings: dict[str, Any] | None = None,
    *,
    vad_spans: Sequence[SpeechSpan] | None = None,
    ctc_runner: Callable[[Path, Path, str, dict[str, Any], threading.Event | None], Any]
    | None = None,
    cancel_event: threading.Event | None = None,
    progress: Callable[[float, str | None], None] | None = None,
) -> CaptionAlignmentResult:
    """Time every cue by its words: many in one run, and alone where that gives nothing."""

    options = normalize_alignment_settings(settings)
    source_text = " ".join(cue.text for cue in cues)
    declared_language = qwen_alignment.source_language(options, "")
    resolved_language = qwen_alignment.source_language(options, source_text) or "auto"
    language_resolution = {
        "requested_language": str(
            options.get("original_language")
            or options.get("source_language")
            or options.get("stt_language")
            or options.get("whisper_language")
            or "auto"
        ),
        "resolved_language": resolved_language,
        "source": "explicit"
        if declared_language
        else "caption_script_hint"
        if resolved_language != "auto"
        else "unresolved",
        "is_detection_proof": False,
    }
    qwen = qwen_alignment.uses_qwen(options, source_text)
    if qwen:
        # Freeze script inference once for this track, not independently for
        # each potentially Han-only cue in a Japanese recording.
        options = {
            **options,
            "original_language": qwen_alignment.source_language(options, source_text),
        }

    def token_count(cue: MediaCue) -> int:
        return len(token_surfaces(cue.text) if qwen else spoken_words(cue.text))

    duration_ms = validate_normalized_wav(normalized_wav)
    clusters, outside = build_overlap_clusters(cues, duration_ms)
    batches = build_alignment_batches(
        clusters,
        duration_ms=duration_ms,
        padding_ms=options["caption_alignment_padding_ms"],
        batch_seconds=options["caption_alignment_batch_seconds"],
    )
    planned_cue_ids = {batch.target_cue_id for batch in batches}
    oversized_cues = tuple(
        cue for cluster in clusters for cue in cluster if cue.id not in planned_cue_ids
    )
    diagnostics = AlignmentDiagnostics(
        resolved_language=resolved_language,
        language_resolution=language_resolution,
        overlap_cluster_count=len(clusters),
        oversized_cue_count=len(oversized_cues),
        ctc_request_count=0,
        first_pass_batch_count=len(batches),  # Fewer with windows, which are made below.
        outside_media_count=len(outside),
        cue_count=len(cues),
        all_token_count=sum(token_count(cue) for cue in cues),
        eligible_token_count=sum(token_count(cue) for cluster in clusters for cue in cluster),
        vad_enabled=vad_spans is not None,
        timing_quality_basis=(
            "vad_midpoint_support_and_temporal_checks"
            if vad_spans is not None
            else "conservative_temporal_span_checks_without_vad"
        ),
        ctc_model=options["caption_alignment_ctc_model"],
        ctc_options={
            key: options[key]
            for key in (
                "caption_alignment_method",
                "caption_alignment_ctc_model",
                "caption_alignment_padding_ms",
                "caption_alignment_batch_seconds",
                "caption_alignment_min_confidence",
                "caption_alignment_fallback_coverage",
            )
        },
    )
    if qwen:
        diagnostics.method = "qwen3_forced_alignment"
        diagnostics.request_strategy = "independent_target_with_following_context"
        diagnostics.ctc_engine = "audio.cpp"
        diagnostics.ctc_model = qwen_alignment.MODEL_ID
        diagnostics.endpoint_strategy = "qwen_native_spans_with_temporal_validation"
    accepted_by_id: dict[str, MediaCue] = {
        cue.id: replace(cue, words=(), timing_confidence=0.0, timing_source="caption")
        for cue in cues
    }
    for cue in outside:
        _record_failure(diagnostics, cue.id, "outside_media")
    for cue in oversized_cues:
        _record_failure(diagnostics, cue.id, "cue_exceeds_ctc_limits")
    vad = tuple(vad_spans or ())
    runner = ctc_runner
    if runner is None:

        def default_runner(
            clip_path: Path,
            text_path: Path,
            output_path: str,
            run_settings: dict[str, Any],
            event: threading.Event | None,
        ):
            return crispasr.run_ctc_alignment(
                clip_path,
                text_path,
                output_path,
                run_settings,
                cancel_event=event,
            )

        runner = default_runner
    with tempfile.TemporaryDirectory(prefix="pandrator-ctc-") as temporary:
        root = Path(temporary)

        prepared_results: dict[str, Any] = {}

        def prepare(batch: AlignmentBatch | AlignmentWindow, stem: str):
            clip, text, output = (root / f"{stem}{suffix}" for suffix in (".wav", ".txt", ".json"))
            if not clip.is_file():
                _write_wave_clip(Path(normalized_wav), clip, batch.start_ms, batch.end_ms)
                text.write_text(" ".join(cue.text for cue in batch.cues), encoding="utf-8")
            return clip, text, output

        def timed_cues(
            batch: AlignmentBatch | AlignmentWindow,
            answer: Any,
            failure_reasons: dict[str, str],
            *,
            ordered: bool = True,
        ) -> tuple[MediaCue, ...]:
            return map_ctc_words_to_cues(
                batch.cues,
                parse_ctc_words(answer, ordered=ordered),
                clip_start_ms=batch.start_ms,
                padding_ms=options["caption_alignment_padding_ms"],
                vad_spans=vad,
                vad_enabled=vad_spans is not None,
                min_confidence=options["caption_alignment_min_confidence"],
                duration_ms=duration_ms,
                failure_reasons=failure_reasons,
                qwen_units=qwen,
            )

        def discard(stem: str) -> None:
            # A long recording must not keep every WAV until the whole job ends.
            for suffix in (".wav", ".txt", ".json"):
                (root / f"{stem}{suffix}").unlink(missing_ok=True)

        def align_window(window: AlignmentWindow, stem: str) -> list[MediaCue]:
            """The captions that get good times here. The others are tried alone."""
            if crispasr.ctc_language_problem(options, "".join(cue.text for cue in window.cues)):
                return []
            clip, text, output = prepare(window, stem)
            try:
                diagnostics.ctc_request_count += 1
                diagnostics.model_session_count += 1
                raw = runner(clip, text, str(output), options, cancel_event)
                mapped = timed_cues(window, raw if raw is not None else output, {}, ordered=False)
            except ProcessCancelled:
                raise
            except _RUN_FAILURES as error:
                logger.info("%d captions are aligned one by one: %s", len(window.targets), error)
                return []
            finally:
                discard(stem)
            return [cue for cue in mapped[: len(window.targets)] if cue.words]

        def execute(
            batch: AlignmentBatch,
            stem: str,
        ) -> MediaCue:
            problem = crispasr.ctc_language_problem(
                options, "".join(cue.text for cue in batch.cues)
            )
            if problem:
                target = next(cue for cue in batch.cues if cue.id == batch.target_cue_id)
                _record_failure(diagnostics, target.id, problem)
                return replace(target, words=(), timing_confidence=0.0, timing_source="caption")
            clip, text, output = prepare(batch, stem)
            try:
                diagnostics.ctc_request_count += 1
                if str(output) in prepared_results:
                    raw = prepared_results[str(output)]
                    if isinstance(raw, Exception):
                        raise raw
                else:
                    diagnostics.model_session_count += 1
                    raw = runner(clip, text, str(output), options, cancel_event)
                failure_reasons: dict[str, str] = {}
                mapped = timed_cues(batch, raw if raw is not None else output, failure_reasons)
                candidate = next(cue for cue in mapped if cue.id == batch.target_cue_id)
                if reason := failure_reasons.get(batch.target_cue_id):
                    _record_failure(diagnostics, batch.target_cue_id, reason)
                return candidate
            except ProcessCancelled:
                raise
            except _RUN_FAILURES as error:
                target = next(cue for cue in batch.cues if cue.id == batch.target_cue_id)
                _record_failure(
                    diagnostics,
                    target.id,
                    str(error) or "ctc_failed",
                )
                return replace(
                    target,
                    words=(),
                    timing_confidence=0.0,
                    timing_source="caption",
                )

        def check_cancelled() -> None:
            if cancel_event is not None and cancel_event.is_set():
                raise ProcessCancelled("Caption alignment was canceled.")

        def tell(done: int) -> None:
            if progress:
                text = f"Aligning captions {min(done + 1, cue_total)} of {cue_total}"
                progress(done / max(1, cue_total), text)

        if not qwen:
            singles = {batch.target_cue_id: batch for batch in batches}
            for cue in cues:
                if cue.id in singles and not spoken_words(cue.text):
                    # A note or dots: nothing that could be heard.
                    _record_failure(diagnostics, cue.id, "no_words")
                    del singles[cue.id]
            cue_total = len(singles)
            windows = build_alignment_windows(
                [
                    spoken
                    for cluster in clusters
                    if (spoken := [cue for cue in cluster if spoken_words(cue.text)])
                ],
                singles=singles,
                duration_ms=duration_ms,
                padding_ms=options["caption_alignment_padding_ms"],
                batch_seconds=options["caption_alignment_batch_seconds"],
                window_seconds=min(60, 2 * options["caption_alignment_batch_seconds"]),
            )
            diagnostics.first_pass_batch_count = (
                len(windows) + cue_total - sum(len(window.targets) for window in windows)
            )
            for number, window in enumerate(windows, start=1):
                check_cancelled()
                tell(cue_total - len(singles))
                for cue in align_window(window, f"window-{number:04d}"):
                    accepted_by_id[cue.id] = cue
                    diagnostics.windowed_cue_count += 1
                    del singles[cue.id]
            batches = tuple(singles.values())
        else:
            cue_total = len(batches)
        aligned_before = cue_total - len(batches)

        for index, batch in enumerate(batches, start=1):
            if qwen and ctc_runner is None and (index - 1) % qwen_alignment.MAX_BATCH_REQUESTS == 0:
                group = batches[index - 1 : index - 1 + qwen_alignment.MAX_BATCH_REQUESTS]
                if progress:
                    progress(
                        (index - 1) / max(1, len(batches)),
                        f"Qwen3: preparing model (1.13 GB download on first use) and aligning cues {index}-{index + len(group) - 1}/{len(batches)}",
                    )
                requests = [
                    prepare(item, f"batch-{number:04d}")
                    for number, item in enumerate(group, start=index)
                ]
                prepared_results.clear()
                try:
                    diagnostics.model_session_count += 1
                    results = qwen_alignment.run_batch(requests, options, cancel_event=cancel_event)
                except ProcessCancelled:
                    raise
                except (qwen_alignment.QwenAlignmentError, OSError, ValueError) as error:
                    results = [error] * len(requests)
                prepared_results.update(
                    (str(request[2]), result)
                    for request, result in zip(requests, results, strict=False)
                )
            check_cancelled()
            tell(aligned_before + index - 1)
            try:
                candidate = execute(batch, f"batch-{index:04d}")
            finally:
                discard(f"batch-{index:04d}")
            check_cancelled()
            accepted_by_id[batch.target_cue_id] = candidate
        check_cancelled()
        if progress and cue_total:
            progress(1.0, f"Aligning captions {cue_total} of {cue_total}")

    diagnostics.accepted_cue_count = sum(bool(cue.words) for cue in accepted_by_id.values())
    diagnostics.accepted_token_count = sum(
        token_count(cue) if qwen else len(cue.words) for cue in accepted_by_id.values() if cue.words
    )
    diagnostics.alignment_coverage = diagnostics.accepted_token_count / max(
        1, diagnostics.all_token_count
    )
    diagnostics.eligible_alignment_coverage = diagnostics.accepted_token_count / max(
        1, diagnostics.eligible_token_count
    )
    diagnostics.alignment_confidence = sum(
        float(cue.timing_confidence or 0) for cue in accepted_by_id.values()
    ) / max(1, len(cues))
    diagnostics.word_count = sum(len(cue.words) for cue in accepted_by_id.values())
    final_failed_ids = {cue.id for cue in accepted_by_id.values() if not cue.words}
    diagnostics.failed_cue_ids = {
        cue_id: reasons
        for cue_id, reasons in diagnostics.failed_cue_ids.items()
        if cue_id in final_failed_ids
    }
    ordered = tuple(accepted_by_id[cue.id] for cue in cues)
    diagnostics.source_timing_offsets = build_source_timing_offsets(cues, ordered)
    return CaptionAlignmentResult(ordered, diagnostics, duration_ms, str(normalized_wav))


def write_diagnostics(result: CaptionAlignmentResult, path: str | Path) -> Path:
    target = Path(path)
    target.write_text(json.dumps(result.metrics, ensure_ascii=False, indent=2), encoding="utf-8")
    return target
