"""Who speaks when, heard once over a whole recording, and given to every word.

audio.cpp hears the recording and gives turns. CrispASR gives one speaker to a whole
segment, so a change of speaker inside a segment was lost.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import unicodedata
import wave
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from http.client import HTTPException
from itertools import accumulate
from pathlib import Path
from typing import Any

import pandrator.logic.dubbing.pinned_models as pinned_models

from .. import audio_cpp_cli
from ..audio_cpp_execution import AudioCppExecutionError, native_audio_cpp_guard
from ..cancellable_process import ProcessCancelled, run_cancellable
from ..model_acquisition import ModelAcquisitionDenied
from .engine_messages import Report, failure_reason
from .word_letters import letter_places

PROGRAM = "audio.cpp"
MODEL = pinned_models.PinnedModel(
    "The speaker recognition model",
    "https://huggingface.co/audio-cpp/Nemotron-3-Diarization-GGUF/resolve/"
    "647d39feaa0e91dca5ce355a95403837b76dff56/nemotron-3-diarization-q8_0.gguf",
    106_675_136,
    "9a737455bd10123bcf1e036d9a0b07b6e8c42e7d0dd1a5ee4141dc386db46d0b",
)
MODEL_FILENAME = MODEL.url.rsplit("/", 1)[-1]
# The first audio.cpp that knows this family of models.
_FIRST_VERSION = (0, 8, 2)
_SAMPLES_PER_MS = 16
# A word outside every turn belongs to the nearest one, if it is as near as this.
_REACH_MS = 1000
# Shorter than this is not taken for a change of speaker.
_SHORT_MS = 300
_BACKENDS = {"cpu", "best", "cuda", "vulkan", "hip", "metal"}


class SpeakerTurnsError(RuntimeError):
    """The turns could not be had; the recording can still be transcribed."""


@dataclass(frozen=True)
class Turn:
    start_ms: int
    end_ms: int
    speaker: int


def model_path() -> Path:
    workspace = os.environ.get("PANDRATOR_WORKSPACE")
    cache = Path(workspace) / "Pandrator/cache" if workspace else Path.home() / ".cache/pandrator"
    return cache / "speakers" / MODEL_FILENAME


def find_program(settings: dict[str, Any]) -> Path:
    """audio.cpp's command, if it is there and can tell speakers apart."""
    program = audio_cpp_cli.find_cli(str(settings.get("qwen_aligner_executable") or ""))
    if program is None or not program.is_file():
        raise SpeakerTurnsError("audio.cpp is not installed.")
    found = audio_cpp_cli.probe(program)
    if found.version is None:
        raise SpeakerTurnsError(found.error or "The version of audio.cpp is not known.")
    if tuple(int(part) for part in found.version.split(".")) < _FIRST_VERSION:
        raise SpeakerTurnsError(f"audio.cpp {found.version} cannot tell speakers apart yet.")
    return program.resolve()


def hear(
    audio_path: str | os.PathLike[str],
    settings: dict[str, Any],
    *,
    cancel_event: threading.Event | None = None,
    run_func: Callable[..., Any] = subprocess.run,
    before_io: Callable[[], None] | None = None,
    report: Report | None = None,
) -> list[Turn]:
    """The turns of a 16 kHz recording. Every failure but a cancel is a ``SpeakerTurnsError``."""

    def check() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise ProcessCancelled("Telling the speakers apart was canceled.")
        if before_io is not None:
            before_io()

    check()
    program = find_program(settings)

    def downloading(_stage: str, done: int, total: int) -> None:
        if report is not None:
            report(done / total, f"Downloading {MODEL_FILENAME}")

    try:
        model = pinned_models.ensure(MODEL, model_path(), cancel_event, downloading)
    except ModelAcquisitionDenied as error:
        raise SpeakerTurnsError(
            "The speaker recognition model for audio.cpp is missing, and only an "
            "Administrator can download it."
        ) from error
    except (OSError, ValueError, HTTPException) as error:
        raise SpeakerTurnsError(
            f"The speaker recognition model could not be fetched: {error}"
        ) from error
    if report is not None:
        report(0.0, "Telling the speakers apart")
    check()
    with tempfile.TemporaryDirectory(prefix="pandrator-speakers-") as folder:
        answer = Path(folder) / "turns.json"
        command = _command(program, model, Path(audio_path), answer, settings)
        try:
            if run_func is subprocess.run:
                with native_audio_cpp_guard(command, cancel_event):
                    check()
                    run_cancellable(
                        command,
                        cancel_event=cancel_event,
                        check=True,
                        capture_output=True,
                        timeout=_time_limit(Path(audio_path)),
                        cwd=str(program.parent),
                    )
            else:
                run_func(command, check=True, capture_output=True, cwd=str(program.parent))
            check()
            return _parse(json.loads(answer.read_text(encoding="utf-8")))
        except subprocess.TimeoutExpired as error:
            raise SpeakerTurnsError("audio.cpp took too long.") from error
        except subprocess.CalledProcessError as error:
            raise SpeakerTurnsError(failure_reason("Telling the speakers apart", error)) from error
        except (OSError, ValueError, AudioCppExecutionError) as error:
            raise SpeakerTurnsError(str(error) or type(error).__name__) from error


def _command(
    program: Path, model: Path, audio: Path, answer: Path, settings: dict[str, Any]
) -> list[str]:
    backend = str(settings.get("stt_compute_backend") or "auto").strip().lower()
    return [
        str(program),
        "--task",
        "diar",
        "--family",
        "nemotron_3_diar",
        "--model",
        str(model),
        "--backend",
        audio_cpp_cli.usable_backend(program, backend if backend in _BACKENDS else "best"),
        "--device",
        str(max(0, int(settings.get("stt_compute_device") or 0))),
        "--threads",
        str(max(1, int(settings.get("stt_threads") or 4))),
        "--audio",
        str(audio.resolve()),
        "--turns-out",
        str(answer),
    ]


def _time_limit(audio: Path) -> float:
    """It hears much faster than people speak, without a graphics card as well."""
    try:
        with wave.open(str(audio), "rb") as source:
            return max(600.0, source.getnframes() / source.getframerate())
    except (EOFError, wave.Error, ZeroDivisionError) as error:
        raise SpeakerTurnsError("The recording is not a WAV file.") from error


def _parse(answer: Any) -> list[Turn]:
    if not isinstance(answer, list):
        raise ValueError("audio.cpp gave no list of turns.")
    numbers: dict[str, int] = {}
    turns = []
    try:
        for item in answer:
            start = round(float(item["start_sample"]) / _SAMPLES_PER_MS)
            end = round(float(item["end_sample"]) / _SAMPLES_PER_MS)
            speaker = numbers.setdefault(str(item["speaker_id"]), len(numbers))
            if 0 <= start < end:
                turns.append(Turn(start, end, speaker))
    except (KeyError, TypeError, OverflowError) as error:
        raise ValueError("audio.cpp gave a turn without its times or speaker.") from error
    return turns


class _Timeline:
    def __init__(self, turns: Sequence[Turn]) -> None:
        self._turns = sorted(turns, key=lambda turn: (turn.start_ms, turn.end_ms))
        self._starts = [turn.start_ms for turn in self._turns]
        # The latest end up to here only rises, so it can be searched like the starts.
        self._ends = list(accumulate((turn.end_ms for turn in self._turns), max))

    def _near(self, start_ms: int, end_ms: int) -> Iterator[tuple[int, int]]:
        """Each turn in reach: how much of this time it covers, or minus its distance."""
        first = bisect_right(self._ends, start_ms - _REACH_MS)
        last = bisect_left(self._starts, end_ms + _REACH_MS)
        for turn in self._turns[first:last]:
            covered = min(end_ms, turn.end_ms) - max(start_ms, turn.start_ms)
            if covered > -_REACH_MS:
                yield covered, turn.speaker

    def of_word(self, start_ms: int, end_ms: int, before: int | None) -> int | None:
        """The turn that covers most of a word; of two equal ones that of the word before."""
        found = max(
            (
                (covered, speaker == before, speaker)
                for covered, speaker in self._near(start_ms, end_ms)
            ),
            key=lambda near: near[:2],
            default=None,
        )
        return None if found is None else found[2]

    def of_passage(self, start_ms: int, end_ms: int) -> int | None:
        """Whoever speaks longest in this time, or is nearest to it."""
        spoken: dict[int, int] = {}
        nearest: dict[int, int] = {}
        for covered, speaker in self._near(start_ms, end_ms):
            spoken[speaker] = spoken.get(speaker, 0) + max(0, covered)
            nearest[speaker] = max(nearest.get(speaker, covered), covered)
        return max(spoken, key=lambda who: (spoken[who], nearest[who]), default=None)


@dataclass
class _Run:
    """Neighbouring words of one speaker."""

    speaker: int
    words: list[int]
    start_ms: int
    end_ms: int


def _span(item: dict[str, Any]) -> tuple[int, int] | None:
    offsets = item.get("offsets")
    if not isinstance(offsets, dict):
        return None
    try:
        start, end = round(float(offsets["from"])), round(float(offsets["to"]))
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return (start, end) if start <= end else None


def _word_speakers(words: Sequence[tuple[int, int, int]], timeline: _Timeline) -> list[int | None]:
    """The speaker of each word (start, end, segment), without changes that are too short."""
    given: list[int | None] = []
    before: int | None = None
    for start_ms, end_ms, _segment in words:
        speaker = timeline.of_word(start_ms, end_ms, before)
        given.append(speaker)
        before = speaker if speaker is not None else before
    runs: list[_Run] = []
    for at, speaker in enumerate(given):
        start_ms, end_ms, _segment = words[at]
        if speaker is None:
            continue
        if runs and runs[-1].speaker == speaker:
            runs[-1].words.append(at)
            runs[-1].end_ms = max(runs[-1].end_ms, end_ms)
        else:
            runs.append(_Run(speaker, [at], start_ms, end_ms))

    def whole_segment(run: _Run) -> bool:
        """Said on its own, as an answer is: that is a change, however short."""
        first, last = run.words[0], run.words[-1]
        return (first == 0 or words[first - 1][2] != words[first][2]) and (
            last == len(words) - 1 or words[last + 1][2] != words[last][2]
        )

    kept: list[_Run] = []
    for at, run in enumerate(runs):
        following = runs[at + 1] if at + 1 < len(runs) else None
        short = len(run.words) == 1 or run.end_ms - run.start_ms <= _SHORT_MS
        if (
            kept
            and following is not None
            and kept[-1].speaker == following.speaker != run.speaker
            and short
            and not whole_segment(run)
        ):
            for word in run.words:
                given[word] = following.speaker
            kept[-1].words += run.words
        elif kept and kept[-1].speaker == run.speaker:
            kept[-1].words += run.words
        else:
            kept.append(run)
    return given


def _cuts(text: str, words: Sequence[str], firsts: Sequence[int]) -> list[int] | None:
    """Where in the text the words with these numbers begin, or None if they are not in it."""
    letters = letter_places(text)
    counts = [len(letter_places(word)) for word in words]
    if [letter for letter, _place in letters] != [
        letter for word in words for letter, _place in letter_places(word)
    ]:
        return None
    begins = [0, *accumulate(counts)]
    cuts = []
    for first in firsts:
        if begins[first] >= len(letters):
            return None
        place = letters[begins[first]][1]
        while place and not text[place - 1].isspace() and not text[place - 1].isalnum():
            place -= 1
        if place and not text[place - 1].isspace():
            # No space between the two words: a closing mark stays with the first.
            while not text[place].isalnum() and unicodedata.category(text[place]) not in (
                "Ps",
                "Pi",
            ):
                place += 1
        cuts.append(place)
    return cuts if cuts == sorted(set(cuts)) and 0 not in cuts else None


def _clock(ms: int) -> str:
    return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"


def _label(speaker: int | None) -> str:
    return "(speaker ?)" if speaker is None else f"(speaker {speaker})"


def _divide(segment: dict[str, Any], speakers: list[int | None]) -> list[dict[str, Any]]:
    """The segment in parts of one speaker each, or whole where its text cannot be cut."""
    words = segment["words"]
    told = [speaker for speaker in speakers if speaker is not None]
    if not told:
        return [{**segment, "speaker": _label(None)}]
    # A word that nobody was heard to say goes with its neighbours.
    current = told[0]
    firsts, owners = [0], [current]
    for at, speaker in enumerate(speakers):
        if speaker is not None and speaker != current:
            current = speaker
            firsts.append(at)
            owners.append(current)
    text = str(segment.get("text") or "")
    cuts = _cuts(text, [str(word.get("text") or "") for word in words], firsts[1:])
    if len(firsts) == 1 or cuts is None:
        most = max(owners, key=told.count)
        return [{**segment, "speaker": _label(most)}]
    parts = []
    span = _span(segment)
    for number, (first, after) in enumerate(zip(firsts, [*firsts[1:], len(words)], strict=True)):
        own = words[first:after]
        spans = [found for word in own if (found := _span(word))]
        start = span[0] if span and number == 0 else min(found[0] for found in spans)
        end = span[1] if span and after == len(words) else max(found[1] for found in spans)
        part = {
            **segment,
            "text": text[([0, *cuts])[number] : ([*cuts, len(text)])[number]].strip(),
            "speaker": _label(owners[number]),
            "offsets": {"from": start, "to": max(start + 1, end)},
            "timestamps": {"from": _clock(start), "to": _clock(max(start + 1, end))},
            "words": own,
        }
        if segment.get("id") and number:
            part["id"] = f"{segment['id']}-{number + 1}"
        parts.append(part)
    return parts


def give_speakers(payload: dict[str, Any], turns: Sequence[Turn]) -> bool:
    """Write who says each word into CrispASR's answer, and divide segments at the changes.

    Says whether a segment was divided. The numbers of the speakers are those of the turns.
    """
    segments = payload.get("transcription")
    if not isinstance(segments, list):
        return False
    timeline = _Timeline(turns)
    timed: list[tuple[int, int, int]] = []
    owners: list[dict[str, Any]] = []
    for number, segment in enumerate(segments):
        if not isinstance(segment, dict) or not isinstance(segment.get("words"), list):
            continue
        for word in segment["words"]:
            if isinstance(word, dict) and (span := _span(word)):
                timed.append((*span, number))
                owners.append(word)
    speaker_of: dict[int, int | None] = {}
    for word, speaker in zip(owners, _word_speakers(timed, timeline), strict=True):
        speaker_of[id(word)] = speaker
        word["speaker"] = _label(speaker)
    divided: list[Any] = []
    for segment in segments:
        if not isinstance(segment, dict):
            divided.append(segment)
            continue
        words = segment.get("words")
        if isinstance(words, list) and words and all(id(word) in speaker_of for word in words):
            divided += _divide(segment, [speaker_of[id(word)] for word in words])
            continue
        span = _span(segment)
        segment["speaker"] = _label(timeline.of_passage(*span) if span else None)
        divided.append(segment)
    payload["transcription"] = divided
    return len(divided) != len(segments)


def as_srt(payload: dict[str, Any]) -> str:
    """The passages of an answer as subtitles, one for each."""
    passages = [
        (span, str(segment.get("text") or "").strip())
        for segment in payload.get("transcription") or []
        if isinstance(segment, dict) and (span := _span(segment))
    ]
    return "\n".join(
        f"{number}\n{_clock(start)} --> {_clock(end)}\n{text}\n"
        for number, ((start, end), text) in enumerate((item for item in passages if item[1]), 1)
    )
