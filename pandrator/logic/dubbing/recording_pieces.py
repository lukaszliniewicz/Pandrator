"""How a recording is cut into the pieces that Whisper and Parakeet hear one by one.

CrispASR 0.8.40 joins the pieces of its own speech detector again and gives neither
engine the longest piece it was asked for. Whisper then listened to minutes at a time
through windows that repeat the text before them, and got stuck in a sentence. So
Pandrator cuts at the pauses itself and hands the pieces over (``--vad-import``).
"""

from __future__ import annotations

import json
import re
import wave
from array import array
from dataclasses import dataclass
from pathlib import Path

Span = tuple[float, float]

_DETECTED = re.compile(r"VAD segment \d+: start = ([\d.]+), end = ([\d.]+)")
_FRAME_SECONDS = 0.1


@dataclass(frozen=True)
class PieceRule:
    """Cut at every pause of this length, and wherever a piece would be longer than this."""

    pause_seconds: float
    longest_seconds: float


def detected_speech(log: str, exported: Path | None = None) -> list[Span]:
    """The stretches of speech that the detector found, in seconds.

    They are read from what CrispASR prints. The file that it writes has them joined again
    wherever a pause is under a second. It counts where the detector found next to nothing
    in a long recording: CrispASR takes that for a fault and writes the whole recording.
    """
    printed = [(float(start), float(end)) for start, end in _DETECTED.findall(log)]
    written = _exported_speech(exported)
    return printed if _length(printed) * 10 >= _length(written) else written


def _exported_speech(exported: Path | None) -> list[Span]:
    try:
        slices = json.loads((exported or Path()).read_text(encoding="utf-8"))["crispasr_vad"]
        return [(item["t0_cs"] / 100, item["t1_cs"] / 100) for item in slices["slices"]]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def _length(spans: list[Span]) -> float:
    return sum(end - start for start, end in spans)


def plan_pieces(speech: list[Span], rule: PieceRule, audio_path: Path | None = None) -> list[Span]:
    """The pieces to transcribe, in order, each from the start to the end of its speech."""
    groups: list[list[Span]] = []
    for span in speech:
        # The detector gives hundredths; their difference as it is would miss a pause by a hair.
        if groups and round(span[0] - groups[-1][-1][1], 2) < rule.pause_seconds:
            groups[-1].append(span)
        else:
            groups.append([span])
    pieces = [piece for group in groups for piece in _cut(group, rule.longest_seconds)]
    return [
        part for piece in pieces for part in _cut_without_pause(piece, rule, audio_path)
    ]


def _cut(group: list[Span], longest: float) -> list[Span]:
    """Cut at the longest pause until every piece is short enough."""
    todo, done = [group], []
    while todo:
        spans = todo.pop()
        start, end = spans[0][0], spans[-1][1]
        if end - start <= longest or len(spans) == 1:
            done.append((start, end))
            continue
        pauses = [
            (after[0] - before[1], index, before[1] - start, end - after[0])
            for index, (before, after) in enumerate(zip(spans, spans[1:], strict=False), 1)
        ]
        # A cut near the edge would leave a scrap that is hard to understand.
        balanced = [pause for pause in pauses if min(pause[2:]) >= longest / 5]
        index = max(balanced or pauses)[1]
        todo += [spans[index:], spans[:index]]
    return done


def _cut_without_pause(piece: Span, rule: PieceRule, audio_path: Path | None) -> list[Span]:
    """Cut speech without any pause at its quietest spot before the limit."""
    parts, (start, end) = [], piece
    while end - start > rule.longest_seconds:
        spot = _quietest_spot(
            audio_path, start + rule.longest_seconds * 0.6, start + rule.longest_seconds
        )
        if spot is None:
            break
        parts.append((start, spot))
        start = spot
    return [*parts, (start, end)]


def _quietest_spot(audio_path: Path | None, first: float, last: float) -> float | None:
    if audio_path is None:
        return None
    try:
        with wave.open(str(audio_path), "rb") as audio:
            if audio.getsampwidth() != 2:
                return None
            rate, channels = audio.getframerate(), audio.getnchannels()
            audio.setpos(min(audio.getnframes(), int(first * rate)))
            samples = array("h", audio.readframes(int((last - first) * rate)))
    except (OSError, EOFError, wave.Error):
        return None
    size = max(1, int(_FRAME_SECONDS * rate)) * channels
    frames = [samples[at : at + size] for at in range(0, len(samples) - size + 1, size)]
    if not frames:
        return None
    quietest = min(range(len(frames)), key=lambda at: sum(map(abs, frames[at])))
    return first + (quietest + 0.5) * _FRAME_SECONDS


def write_pieces(path: Path, pieces: list[Span], rule: PieceRule, sample_rate: int = 16000) -> None:
    """Write the pieces as CrispASR reads them with ``--vad-import``."""
    slices = [
        {
            "start": round(start * sample_rate),
            "end": round(end * sample_rate),
            "t0_cs": round(start * 100),
            "t1_cs": round(end * 100),
        }
        for start, end in pieces
    ]
    content = {
        "version": 1,
        "kind": "chunks",
        "sample_rate": sample_rate,
        "chunk_cs": round(rule.longest_seconds * 100),
        "num_slices": len(slices),
        "slices": slices,
    }
    path.write_text(json.dumps({"crispasr_vad": content}), encoding="utf-8")
