"""Whole local transcriptions, with a small program in the place of the engines."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading
import wave
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from pandrator.logic import cancellable_process
from pandrator.logic.audio_cpp_cli import CliProbe
from pandrator.logic.cancellable_process import run_cancellable
from pandrator.logic.dubbing import crispasr, qwen_alignment, qwen_asr, speaker_turns, transcription
from pandrator.logic.dubbing.crispasr import CrispASRError
from pandrator.logic.dubbing.engine_messages import (
    Bar,
    error_reason,
    recognition_listener,
)
from pandrator.logic.media import media_process
from pandrator.logic.model_acquisition import model_acquisition_scope
from pandrator.web.artifacts.artifacts import ArtifactService
from pandrator.web.db.database import Database
from pandrator.web.db.models import Artifact, Segment, TimedWord
from pandrator.web.sessions.sessions import SessionService
from pandrator.web.workflow.workflow_handlers import WorkflowHandlers
from tests.web_test_support import prepare_web_test_data_root

pytestmark = pytest.mark.usefixtures("home_without_models", "host_model_acquisition")

# Writes what CrispASR and audio.cpp write, as plan.json beside it says.
PROGRAM = """
import json, pathlib, sys, wave

here = pathlib.Path(__file__).parent
plan = json.loads((here / "plan.json").read_text(encoding="utf-8"))
args = sys.argv[1:]
with (here / "calls.jsonl").open("a", encoding="utf-8") as calls:
    calls.write(json.dumps(args) + "\\n")


def value(name):
    return args[args.index(name) + 1]


def say(text):
    print(text, file=sys.stderr, flush=True)


def write(path, content):
    pathlib.Path(path).write_text(json.dumps(content, ensure_ascii=False), encoding="utf-8")


def clock(ms):
    return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"


if "--turns-out" in args:
    for line in plan.get("turns_say", []):
        say(line)
    if plan.get("turns") is None:
        sys.exit(1)
    write(value("--turns-out"), plan["turns"])
elif "--align-only" in args:
    text = pathlib.Path(value("--text-file")).read_text(encoding="utf-8")
    if any(part in text for part in plan.get("unaligned", [])):
        say(f"crispasr[align-only]: transcript='{text}'")
        for line in plan["align_says"]:
            say(line)
        sys.exit(10)
    with wave.open(value("-f")) as clip:
        seconds = clip.getnframes() / clip.getframerate()
    words = text.split()
    step = (seconds - 1.0) / len(words)
    write(
        value("--align-output"),
        [
            {"word": word, "start": 0.5 + at * step, "end": 0.5 + (at + 1) * step}
            for at, word in enumerate(words)
        ],
    )
else:
    for line in plan.get("says", []):
        say(line)
    if plan.get("exit"):
        sys.exit(plan["exit"])
    base = value("-of")
    write(f"{base}.json", plan["heard"])
    with open(f"{base}.srt", "w", encoding="utf-8") as srt:
        for at, item in enumerate(plan["heard"]["transcription"], 1):
            times = item["offsets"]
            srt.write(f"{at}\\n{clock(times['from'])} --> {clock(times['to'])}\\n{item['text']}\\n\\n")
"""


def _wav(path: Path, seconds: float, *, rate: int = 16000) -> Path:
    with wave.open(str(path), "wb") as target:
        target.setnchannels(1)
        target.setsampwidth(2)
        target.setframerate(rate)
        target.writeframes(b"\0\0" * int(seconds * rate))
    return path


def _segment(
    start: int, end: int, text: str, speaker: str = "", *, words: bool = True
) -> dict[str, Any]:
    """What an engine writes for one passage, its words spread evenly."""
    segment: dict[str, Any] = {"offsets": {"from": start, "to": end}, "text": text}
    if speaker:
        segment["speaker"] = speaker
    if words:
        parts = text.split()
        step = (end - start) / len(parts)
        segment["words"] = [
            {
                "text": part,
                "offsets": {
                    "from": round(start + at * step),
                    "to": round(start + (at + 1) * step),
                },
            }
            for at, part in enumerate(parts)
        ]
    return segment


class Engines:
    """The stand-in, what it is to say, and what it was asked."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.program = folder / "engine.py"
        self.program.write_text(PROGRAM, encoding="utf-8")
        self.plan(heard={"transcription": []})

    def plan(self, **plan: Any) -> None:
        (self.folder / "plan.json").write_text(json.dumps(plan), encoding="utf-8")

    def heard(self, backend: str, *segments: dict[str, Any], **plan: Any) -> None:
        header = {"backend": backend, "language": "en"}
        self.plan(heard={"crispasr": header, "transcription": list(segments)}, **plan)

    def start(self, command: Any, **options: Any) -> Any:
        return run_cancellable([sys.executable, str(self.program), *command[1:]], **options)

    @property
    def calls(self) -> list[list[str]]:
        calls = self.folder / "calls.jsonl"
        if not calls.exists():
            return []
        return [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def engines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Engines:
    folder = tmp_path / "engines"
    folder.mkdir()
    stand_in = Engines(folder)
    model = folder / "model.gguf"
    model.write_bytes(b"GGUF")
    for name in (
        "_prefetch_windows_model",
        "_prefetch_windows_vad_model",
        "_prefetch_windows_moss_aligner",
    ):
        monkeypatch.setattr(crispasr, name, lambda *_a, **_k: model)
    monkeypatch.setattr(crispasr, "resolve_executable", lambda *_a, **_k: "crispasr")
    monkeypatch.setattr(crispasr, "run_cancellable", stand_in.start)
    monkeypatch.setattr(qwen_asr, "run_cancellable", stand_in.start)
    monkeypatch.setattr(qwen_asr, "resolve_executable", lambda *_a, **_k: Path("crispasr"))
    monkeypatch.setattr(qwen_asr, "_verify_qwen_runtime", lambda *_a: None)
    monkeypatch.setattr(qwen_asr, "ensure_asr_model", lambda *_a, **_k: model)
    monkeypatch.setattr(qwen_asr, "ensure_aligner_model", lambda *_a, **_k: model)
    monkeypatch.setattr(qwen_alignment.audio_cpp_cli, "find_cli", lambda _configured: None)
    return stand_in


def _hear(
    tmp_path: Path, engine: str, *, seconds: float = 12, progress: Any = None, **settings: Any
) -> tuple[str, dict[str, Any]]:
    """Transcribe a recording; its subtitles and its words."""
    result = transcription.transcribe_source_file_with_metadata(
        tmp_path / "session",
        _wav(tmp_path / "recording.wav", seconds),
        {
            "stt_engine": engine,
            "stt_language": "en",
            "stt_compute_backend": "cpu",
            "crispasr_vad_enabled": False,
            **settings,
        },
        source_is_normalized=True,
        cancel_event=threading.Event(),
        progress_callback=progress,
    )
    return (
        Path(result.srt_path).read_text(encoding="utf-8"),
        json.loads(Path(result.word_timestamps_path).read_text(encoding="utf-8")),
    )


# What the engine says while it works


def test_messages_arrive_while_the_program_works_and_an_error_in_them_does_not_matter(
    tmp_path, caplog
):
    seen = tmp_path / "seen"
    child = (
        "import pathlib, sys, time\n"
        "print('zażółć', file=sys.stderr, flush=True)\n"
        "for _ in range(3000):\n"
        f"    if pathlib.Path({str(seen)!r}).exists(): break\n"
        "    time.sleep(0.01)\n"
        "else: sys.exit(3)\n"
        "sys.stderr.write('second' + chr(10) + 'without an end')\n"
    )
    heard = []

    def listen(line):
        heard.append(line)
        seen.touch()
        raise ValueError("nobody listens")

    for event in (threading.Event(), None):
        heard.clear()
        seen.unlink(missing_ok=True)
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            ended = run_cancellable(
                [sys.executable, "-X", "utf8", "-c", child],
                cancel_event=event,
                check=True,
                capture_output=True,
                on_stderr=listen,
            )
        assert heard == ["zażółć", "second", "without an end"]
        assert ended.stderr.decode("utf-8").split() == "zażółć second without an end".split()
        assert len(caplog.records) == 1


@pytest.mark.parametrize("media", [False, True])
def test_a_program_whose_messages_cannot_be_followed_is_ended(monkeypatch, media):
    started = []
    popen = subprocess.Popen

    def start(*args, **kwargs):
        started.append(popen(*args, **kwargs))
        return started[-1]

    def refused(_output):
        raise OSError("Too many open files")

    module = media_process if media else cancellable_process
    monkeypatch.setattr(module, "ChildOutput", refused)
    monkeypatch.setattr(module.subprocess, "Popen", start)
    command = [sys.executable, "-c", "import time; time.sleep(60)"]
    with pytest.raises(OSError, match="Too many"):
        if media:
            media_process.run_media_process(command, progress_callback=lambda _record: None)
        else:
            run_cancellable(command, on_stderr=lambda _line: None)
    assert started[0].poll() is not None


def test_reading_along_moves_nothing_that_the_program_writes():
    """On Windows a look used to send the program back to the start of its own file."""
    child = (
        "import sys, time\n"
        "for block in range(5):\n"
        "    for line in range(2000): print(f'{block} {line}', file=sys.stderr)\n"
        "    sys.stderr.flush(); time.sleep(0.25)\n"
    )
    written = [f"{block} {line}" for block in range(5) for line in range(2000)]
    heard = []
    ended = run_cancellable(
        [sys.executable, "-c", child], check=True, capture_output=True, on_stderr=heard.append
    )
    assert heard == written
    assert ended.stderr.decode("ascii").splitlines() == written


def test_the_bar_says_whole_percents_once_a_second_and_never_goes_back():
    now = [100.0]
    shown = []
    bar = Bar(lambda value, text: shown.append((round(value, 3), text)))
    bar.step(0.2)(1.0, "Downloading a model")
    listen = recognition_listener(bar.step(1.0), clock=lambda: now[0])
    for seconds, line in (
        (0, "crispasr: progress =   5% (1/20 slices)"),
        (0.5, "crispasr: progress =  10% (2/20 slices)"),
        (1.0, "crispasr: progress =  15% (3/20 slices)"),
        (3.0, "crispasr: progress =  15% (3/20 slices)"),
        (4.0, "crispasr: progress =  10% (2/20 slices)"),
        (5.0, "whisper_print_progress_callback: progress =  90%"),
        (6.0, "crispasr: progress = soon"),
        (7.0, "crispasr: progress = 100% (20/20 slices)"),
    ):
        now[0] = 100.0 + seconds
        listen(line)
    assert shown == [
        (0.2, "Downloading a model"),
        (0.24, "Running speech recognition, 5 %"),
        (0.32, "Running speech recognition, 15 %"),
        (1.0, "Running speech recognition, 100 %"),
    ]


@pytest.mark.parametrize("engine", ["whisper", "parakeet", "moss", "qwen3"])
def test_a_transcription_shows_how_far_the_engine_has_come(engines, tmp_path, engine):
    engines.heard(
        "moss-diarize" if engine == "moss" else engine,
        _segment(0, 4000, "One two three four.", words=engine != "moss"),
        says=["loading a model", "crispasr: progress =  45% (9/20 slices)"],
    )
    shown: list[tuple[float, str | None]] = []
    _hear(tmp_path, engine, progress=lambda value, text=None: shown.append((value, text)))
    values = [value for value, _text in shown]
    assert values == sorted(values)
    at = dict((text, value) for value, text in shown)
    assert 0.22 < at["Running speech recognition, 45 %"] < 0.6
    assert at["Speech recognition complete; composing subtitles"] == 0.82


# Short reasons, and no result thrown away

MISSING_MODEL = [
    "crispasr[align-only]: aligner=/home/someone/models/aligner.gguf",
    "gguf_init_from_file: failed to open GGUF file '/home/someone/models/aligner.gguf' "
    "(No such file or directory)",
    "ggml_vulkan: 0 = AMD Radeon RX 480 Graphics (RADV POLARIS10) (radv) | uma: 0 | fp16: 0",
    "crispasr[aligner]: failed to load '/home/someone/models/aligner.gguf'",
    "crispasr[align-only]: alignment failed or produced no words.",
]


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        (MISSING_MODEL, "crispasr[aligner]: failed to load '.../aligner.gguf'"),
        (
            ["canary_ctc: vocab=16384", MISSING_MODEL[-1]],
            "crispasr[align-only]: alignment failed or produced no words.",
        ),
        (
            ["ggml_vulkan: Device memory allocation of size 900 failed.", "a", "", "b", "c"],
            "ggml_vulkan: Device memory allocation of size 900 failed.",
        ),
        (
            ["one", "two", "three", "crispasr: progress =  50% (1/2 slices)", "four"],
            "two; three; four",
        ),
        (['moss_diarize: 9 tokens: "[S01] What an error I made"', "stopped"], "stopped"),
        ([], ""),
    ],
)
def test_the_reason_is_the_line_that_names_it(lines, expected):
    assert error_reason("\n".join(lines)) == expected


def test_a_failed_transcription_gives_a_short_reason_and_logs_the_rest(engines, tmp_path, caplog):
    noise = [f"ggml: tensor {number} of the model is loaded" for number in range(500)]
    engines.plan(says=[*noise, "ggml: out of memory", "crispasr: giving up"], exit=3)
    with caplog.at_level(logging.ERROR), pytest.raises(CrispASRError) as caught:
        _hear(tmp_path, "whisper")
    assert str(caught.value) == "CrispASR transcription failed: ggml: out of memory"
    assert "tensor 0 of the model" in caplog.text and "giving up" in caplog.text


@pytest.mark.parametrize(
    ("seconds", "chosen", "expected"),
    [(60, None, 3600), (2000, None, 6000), (2000, 3600, 6000), (2000, 900, 900)],
)
def test_the_time_limit_of_qwen_grows_with_the_recording(
    engines, tmp_path, monkeypatch, seconds, chosen, expected
):
    limits = []
    monkeypatch.setattr(
        qwen_asr,
        "_run_tool",
        lambda _command, **options: (
            limits.append(options["timeout"]) or SimpleNamespace(stdout=b"", stderr=b"")
        ),
    )
    settings = {} if chosen is None else {"qwen_asr_timeout_seconds": chosen}
    with pytest.raises(qwen_asr.QwenASRError):
        qwen_asr.transcribe(
            _wav(tmp_path / "long.wav", seconds, rate=100),
            session_dir=tmp_path,
            output_name="long",
            settings={"stt_language": "en", "stt_compute_backend": "cpu", **settings},
        )
    assert limits == [expected]


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A project with a recording; `transcribe` runs its stage and reads what was stored."""
    paths = prepare_web_test_data_root(tmp_path / "data")
    database = Database(paths.database)
    try:
        record = SessionService(database).create("A conversation", workflow_kind="voiceover")
        source = paths.root / "source.wav"
        _wav(source, 12)
        artifact = ArtifactService(database, paths).register(
            source, kind="audio", role="upload", session_id=record.id
        )
        monkeypatch.setattr(
            transcription,
            "extract_audio",
            lambda _source, folder, name, **_k: str(_wav(Path(folder) / f"{name}.wav", 12)),
        )
        handlers = WorkflowHandlers(database, paths)

        def transcribe(engine: str, **settings: Any) -> SimpleNamespace:
            result = handlers.transcribe(
                {
                    "session_id": record.id,
                    "source_artifact_id": artifact.id,
                    "settings": {
                        "stt_engine": engine,
                        "stt_language": "en",
                        "stt_compute_backend": "cpu",
                        "crispasr_vad_enabled": False,
                        **settings,
                    },
                },
                lambda *_: None,
                threading.Event(),
            )
            with database.session() as session:
                of = result["revision_id"]
                captions = session.scalars(
                    select(Segment).where(Segment.revision_id == of).order_by(Segment.ordinal)
                ).all()
                words = session.scalars(
                    select(TimedWord).where(TimedWord.revision_id == of).order_by(TimedWord.ordinal)
                ).all()
                stored = session.get_one(Artifact, result["word_timestamps_artifact_id"])
                return SimpleNamespace(
                    captions=[
                        (row.speaker, row.text, row.start_ms, row.end_ms) for row in captions
                    ],
                    words=[(row.speaker, row.text) for row in words],
                    speaker_count=result["speaker_count"],
                    metadata=json.loads(
                        (paths.root / stored.relative_path).read_text(encoding="utf-8")
                    ),
                )

        yield transcribe
    finally:
        database.dispose()


def _conversation() -> list[dict[str, Any]]:
    return [
        _segment(500, 3000, "Where should we begin today?", "(Speaker 1) ", words=False),
        _segment(3500, 6000, "With the microphone, I think.", "(Speaker 2) ", words=False),
        _segment(7000, 10000, "Then we need a quiet room.", "(Speaker 1) ", words=False),
    ]


def test_a_passage_of_moss_that_cannot_be_aligned_keeps_its_own_time(engines, project, caplog):
    engines.heard(
        "moss-diarize", *_conversation(), unaligned=["microphone"], align_says=MISSING_MODEL
    )
    stored = project("moss")
    assert [(speaker, text) for speaker, text, _start, _end in stored.captions] == [
        ("Speaker 1", "Where should we begin today?"),
        ("Speaker 2", "With the microphone, I think."),
        ("Speaker 1", "Then we need a quiet room."),
    ]
    assert stored.captions[1][2:] == (3500, 6000)
    assert [text for _speaker, text in stored.words] == [
        *"Where should we begin today?".split(),
        *"Then we need a quiet room.".split(),
    ]
    assert stored.speaker_count == 2
    outcome = stored.metadata["pandrator_ctc_alignment"]
    assert (outcome["accepted_turns"], outcome["failed_turns"]) == (2, 1)
    kept = stored.metadata["transcription"][1]
    assert "words" not in kept
    assert kept["pandrator_forced_alignment"] == {
        "status": "rejected",
        "reason": "crispasr[aligner]: failed to load '.../aligner.gguf'",
        "timing_source": "native_turn",
    }
    # What was said stays out of the reason; the whole log is there once.
    assert "microphone" not in outcome["reason"]
    assert caplog.text.count("failed to open GGUF file") == 1


def test_a_transcript_of_moss_is_kept_when_nothing_can_be_aligned(engines, project):
    engines.heard("moss-diarize", *_conversation(), unaligned=[""], align_says=MISSING_MODEL)
    stored = project("moss")
    assert [caption[0] for caption in stored.captions] == ["Speaker 1", "Speaker 2", "Speaker 1"]
    assert [caption[2:] for caption in stored.captions] == [
        (500, 3000),
        (3500, 6000),
        (7000, 10000),
    ]
    assert stored.words == []
    assert stored.metadata["pandrator_ctc_alignment"]["failed_turns"] == 3
    assert "failed to load" in stored.metadata["pandrator_ctc_alignment"]["reason"]


def test_malformed_times_of_one_passage_cost_only_that_passage(engines, project, monkeypatch):
    engines.heard("moss-diarize", *_conversation())
    start = engines.start

    def malformed(command, **options):
        ended = start(command, **options)
        if "--align-only" in command and len(engines.calls) == 3:
            Path(command[command.index("--align-output") + 1]).write_text(
                '[{"word": "With", "start": "soon"}]', encoding="utf-8"
            )
        return ended

    monkeypatch.setattr(crispasr, "run_cancellable", malformed)
    stored = project("moss")
    assert len(stored.captions) == 3
    assert [text for _speaker, text in stored.words][:5] == "Where should we begin today?".split()
    assert stored.metadata["pandrator_ctc_alignment"]["failed_turns"] == 1


def test_cancelling_the_alignment_of_moss_is_not_a_passage_without_times(
    engines, tmp_path, monkeypatch
):
    engines.heard("moss-diarize", *_conversation())
    event = threading.Event()
    start = engines.start

    def cancel(command, **options):
        if "--align-only" in command:
            event.set()
        return start(command, **options)

    monkeypatch.setattr(crispasr, "run_cancellable", cancel)
    with pytest.raises(crispasr.ProcessCancelled):
        crispasr.transcribe(
            _wav(tmp_path / "recording.wav", 12),
            session_dir=tmp_path / "session",
            output_name="recording",
            settings={"stt_engine": "moss", "stt_language": "en", "stt_compute_backend": "cpu"},
            cancel_event=event,
        )
    assert sum("--align-only" in call for call in engines.calls) <= 1


def test_an_engine_that_writes_nothing_says_why_in_short(engines, tmp_path, monkeypatch):
    log = b"\n".join([b"loading"] * 400 + [b"crispasr: no space left on device", b"done"])
    monkeypatch.setattr(
        crispasr, "run_cancellable", lambda *_a, **_k: SimpleNamespace(stdout=b"", stderr=log)
    )
    with pytest.raises(CrispASRError) as caught:
        _hear(tmp_path, "whisper")
    assert str(caught.value).endswith(
        "both SRT and full JSON output. crispasr: no space left on device"
    )


def test_the_end_of_a_program_without_a_word_is_still_a_reason():
    from pandrator.logic.dubbing.engine_messages import failure_reason

    ended = subprocess.CalledProcessError(-9, ["/opt/crispasr/crispasr", "-f"], stderr=b"")
    assert failure_reason("The engine", ended) == "crispasr ended with code -9"


# Every word has its speaker


def _turns(*turns: tuple[int, int, int]) -> list[dict[str, Any]]:
    """What audio.cpp writes: samples at 16 kHz."""
    return [
        {
            "start_sample": start * 16,
            "end_sample": end * 16,
            "speaker_id": f"speaker_{speaker}",
            "confidence": 0.99,
        }
        for start, end, speaker in turns
    ]


@pytest.fixture
def audio_cpp(engines, monkeypatch):
    """audio.cpp is installed, in the version this returns a setter for."""

    def install(version: str | None = "0.9.9") -> None:
        found = CliProbe(version, frozenset({"cpu"}), None if version else "It did not answer.")
        monkeypatch.setattr(speaker_turns.audio_cpp_cli, "find_cli", lambda _asked: engines.program)
        monkeypatch.setattr(speaker_turns.audio_cpp_cli, "probe", lambda _program: found)

    monkeypatch.setattr(speaker_turns, "run_cancellable", engines.start)
    monkeypatch.setattr(
        speaker_turns.pinned_models, "ensure", lambda *_a, **_k: engines.folder / "model.gguf"
    )
    install()
    return install


DIALOGUE = "Where should we begin? With the microphone. Yes, but we need a room first."


@pytest.mark.parametrize("engine", ["whisper", "parakeet", "qwen3"])
def test_a_change_of_speaker_inside_a_passage_divides_it(engines, audio_cpp, project, engine):
    engines.heard(
        engine,
        _segment(0, 7000, DIALOGUE),
        _segment(7500, 9000, "I agree."),
        turns=_turns((0, 2000, 4), (2000, 3480, 2), (3550, 7000, 4), (7400, 9100, 2)),
    )
    stored = project(engine, diarization_enabled=True)
    assert [(speaker, text) for speaker, text, _start, _end in stored.captions] == [
        ("speaker 1", "Where should we begin?"),
        ("speaker 2", "With the microphone."),
        ("speaker 1", "Yes, but we need a room first."),
        ("speaker 2", "I agree."),
    ]
    assert [speaker for speaker, _text in stored.words] == [
        *["speaker 1"] * 4,
        *["speaker 2"] * 3,
        *["speaker 1"] * 7,
        *["speaker 2"] * 2,
    ]
    assert stored.speaker_count == 2
    parts = stored.metadata["transcription"]
    assert " ".join(part["text"] for part in parts[:3]) == DIALOGUE
    assert [(part["offsets"]["from"], part["offsets"]["to"]) for part in parts] == [
        (0, 2000),
        (2000, 3500),
        (3500, 7000),
        (7500, 9000),
    ]
    assert parts[1]["timestamps"] == {"from": "00:00:02,000", "to": "00:00:03,500"}
    metadata = stored.metadata["metadata"]
    assert metadata["diarization_method"] == "sortformer"
    assert metadata["diarization_program"] == "audio.cpp"
    assert "diarization_fallback_reason" not in metadata
    heard, recognised = engines.calls
    assert heard[heard.index("--family") + 1] == "nemotron_3_diar"
    assert heard[heard.index("--task") + 1] == "diar"
    assert "--diarize" not in recognised


def test_the_subtitles_without_word_times_are_divided_as_well(engines, audio_cpp, tmp_path):
    engines.heard(
        "whisper",
        _segment(0, 7000, DIALOGUE),
        turns=_turns((0, 2000, 0), (2000, 3500, 1), (3500, 7000, 0)),
    )
    result = transcription.transcribe_source_file_with_metadata(
        tmp_path / "session",
        _wav(tmp_path / "recording.wav", 12),
        {
            "stt_engine": "whisper",
            "stt_language": "en",
            "stt_compute_backend": "cpu",
            "crispasr_vad_enabled": False,
            "diarization_enabled": True,
        },
        source_is_normalized=True,
        require_word_timestamps=False,
        cancel_event=threading.Event(),
    )
    assert Path(result.srt_path).read_text(encoding="utf-8").split("\n\n")[1].splitlines() == [
        "2",
        "00:00:02,000 --> 00:00:03,500",
        "With the microphone.",
    ]


def test_a_long_recording_of_moss_has_one_numbering_even_without_word_times(
    engines, audio_cpp, project
):
    """MOSS begins to count afresh in each piece; here with pieces of five seconds."""
    first, second, third = _conversation()
    engines.heard(
        "moss-diarize",
        first,
        {**second, "speaker": "(Speaker 1) "},
        third,
        unaligned=["microphone"],
        align_says=MISSING_MODEL,
        turns=_turns((400, 3100, 0), (3400, 6100, 1), (6900, 9900, 0)),
    )
    stored = project("moss", stt_chunk_seconds=5)
    assert [caption[0] for caption in stored.captions] == ["speaker 1", "speaker 2", "speaker 1"]
    assert stored.captions[1][1] == "With the microphone, I think."


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("no program", "audio.cpp is not installed."),
        ("old program", "audio.cpp 0.8.1 cannot tell speakers apart yet."),
        ("unknown program", "It did not answer."),
        ("no memory", "ggml: out of memory"),
        ("malformed", "audio.cpp gave a turn without its times or speaker."),
    ],
)
def test_crispasr_tells_the_speakers_apart_where_audio_cpp_cannot(
    engines, audio_cpp, project, monkeypatch, fault, reason
):
    turns: Any = [{"start_sample": 0}] if fault == "malformed" else None
    engines.heard(
        "whisper",
        _segment(0, 3000, "Where should we begin?", "(speaker 0)"),
        _segment(3000, 7000, "With the microphone.", "(speaker 1)"),
        turns=turns,
        turns_say=["loading", "ggml: out of memory", "stopped"],
    )
    if fault == "no program":
        monkeypatch.setattr(speaker_turns.audio_cpp_cli, "find_cli", lambda _asked: None)
    elif fault != "no memory" and fault != "malformed":
        audio_cpp("0.8.1" if fault == "old program" else None)
    stored = project("whisper", diarization_enabled=True)
    assert [caption[0] for caption in stored.captions] == ["speaker 1", "speaker 2"]
    metadata = stored.metadata["metadata"]
    assert metadata["diarization_program"] == "crispasr"
    assert metadata["diarization_fallback_reason"] == reason
    assert "--diarize" in engines.calls[-1]


def test_who_may_not_fetch_the_model_gets_what_is_there(engines, tmp_path, monkeypatch):
    engines.heard("whisper", _segment(0, 3000, "Where should we begin?", "(speaker 0)"))
    monkeypatch.setattr(speaker_turns.audio_cpp_cli, "find_cli", lambda _asked: engines.program)
    monkeypatch.setattr(
        speaker_turns.audio_cpp_cli, "probe", lambda _program: CliProbe("0.9.9", frozenset())
    )
    monkeypatch.setattr(
        speaker_turns, "run_cancellable", lambda *_a, **_k: pytest.fail("It had no model.")
    )
    cache = tmp_path / "crispasr"
    cache.mkdir()
    (cache / crispasr.NEMOTRON_DIARIZATION_ARTIFACT.filename).write_bytes(b"GGUF")
    with model_acquisition_scope(None):
        _subtitles, words = _hear(
            tmp_path, "whisper", diarization_enabled=True, crispasr_cache_dir=str(cache)
        )
    assert "only an Administrator" in words["metadata"]["diarization_fallback_reason"]
    assert "--diarize" in engines.calls[-1]


def test_a_cancel_while_the_speakers_are_told_apart_ends_the_run(
    engines, audio_cpp, tmp_path, monkeypatch
):
    event = threading.Event()

    def cancel(_command, **_options):
        event.set()
        raise crispasr.ProcessCancelled("stopped")

    monkeypatch.setattr(speaker_turns, "run_cancellable", cancel)
    with pytest.raises(crispasr.ProcessCancelled):
        crispasr.transcribe(
            _wav(tmp_path / "recording.wav", 12),
            session_dir=tmp_path / "session",
            output_name="recording",
            settings={"stt_engine": "whisper", "stt_language": "en", "diarization_enabled": True},
            cancel_event=event,
        )
    assert engines.calls == []


def test_speakers_are_numbered_by_who_says_the_first_word():
    def word(text, speaker, at):
        return {"text": text, "speaker": speaker, "offsets": {"from": at, "to": at + 300}}

    # The passage carries the speaker of most of it, who does not begin it.
    payload = {
        "transcription": [
            {
                "text": "Twenty one of them left.",
                "speaker": "(speaker 1)",
                "offsets": {"from": 0, "to": 2000},
                "words": [
                    word("21", "(speaker 0)", 0),
                    word("of", "(speaker 1)", 400),
                    word("them", "(speaker 1)", 800),
                ],
            }
        ]
    }
    crispasr.normalize_speakers(payload)
    passage = payload["transcription"][0]
    assert [item["speaker"] for item in passage["words"]][:2] == ["(speaker 1)", "(speaker 2)"]
    assert passage["speaker"] == "(speaker 2)"


def _given(
    segments: list[dict[str, Any]], *turns: tuple[int, int, int]
) -> list[tuple[str, str, list[str]]]:
    payload = {"transcription": segments}
    speaker_turns.give_speakers(payload, speaker_turns._parse(_turns(*turns)))
    crispasr.normalize_speakers(payload)
    return [
        (
            item["speaker"],
            item["text"],
            [
                "".join(character for character in word["speaker"] if character.isdigit())
                for word in item["words"]
            ],
        )
        for item in payload["transcription"]
    ]


def test_a_word_goes_to_the_turn_that_covers_it_or_is_near():
    # One second for each word: covered, half and half, near, and too far from any turn.
    words = _segment(0, 7000, "one two three four five six seven")
    found = _given([words], (0, 1500, 0), (1500, 3000, 1))
    assert found == [
        ("(speaker 1)", "one two", ["1", "1"]),
        ("(speaker 2)", "three four five six seven", ["2", "2", "", "", ""]),
    ]


@pytest.mark.parametrize(
    ("turns", "parts"),
    [
        # "mhm" while somebody else speaks is no change.
        (((0, 2000, 0), (2000, 3000, 1), (3000, 6000, 0)), ["one two three four five six"]),
        (
            ((0, 2000, 0), (2000, 4000, 1), (4000, 6000, 0)),
            ["one two", "three four", "five six"],
        ),
        # Nobody is heard at all.
        ((), ["one two three four five six"]),
    ],
)
def test_one_word_of_another_speaker_does_not_divide_a_passage(turns, parts):
    assert [
        item[1] for item in _given([_segment(0, 6000, "one two three four five six")], *turns)
    ] == parts


def test_a_short_answer_that_is_a_passage_of_its_own_keeps_its_speaker():
    found = _given(
        [
            _segment(0, 2000, "Ready now?"),
            _segment(2200, 2500, "Yes."),
            _segment(3000, 5000, "Good, begin."),
        ],
        (0, 2000, 0),
        (2200, 2500, 1),
        (3000, 5000, 0),
    )
    assert [item[0] for item in found] == ["(speaker 1)", "(speaker 2)", "(speaker 1)"]


@pytest.mark.parametrize(
    ("text", "words", "second", "expected"),
    [
        ('He said: "No!" "Why not?"', None, 3, ['He said: "No!"', '"Why not?"']),
        ("¿Vienes ya? ¡Sí, claro!", None, 2, ["¿Vienes ya?", "¡Sí, claro!"]),
        ("你好吗。我很好。", "你好 吗。 我 很好。", 2, ["你好吗。", "我很好。"]),
        # The engine writes the accents of a word apart.
        (
            "Zażółć gęślą jaźń tu.",
            "Zażółć gęślą jaz\u0301n\u0301 tu.",
            2,
            ["Zażółć gęślą", "jaźń tu."],
        ),
        # The words are not those of the text: it stays whole.
        ("Twenty one of them left.", "21 of them left.", 2, ["Twenty one of them left."]),
    ],
)
def test_the_parts_of_a_passage_are_its_text(text, words, second, expected):
    segment = _segment(0, 4000, words or text)
    segment["text"] = text
    change = segment["words"][second]["offsets"]["from"]
    found = _given([segment], (0, change, 0), (change, 4000, 1))
    assert [item[1] for item in found] == expected


def test_hours_of_words_are_given_their_speakers():
    segments = [
        _segment(at * 3000, at * 3000 + 2900, "one two three four five six seven eight")
        for at in range(6000)
    ]
    turns = [(at * 3000, at * 3000 + 2950, at % 4) for at in range(6000)]
    found = _given(segments, *turns)
    assert len(found) == 6000
    assert [item[0] for item in found[:5]] == [
        "(speaker 1)",
        "(speaker 2)",
        "(speaker 3)",
        "(speaker 4)",
        "(speaker 1)",
    ]
