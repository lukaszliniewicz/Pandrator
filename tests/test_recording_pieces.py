"""Whisper and Parakeet hear a recording in pieces that Pandrator cuts at its pauses."""

from __future__ import annotations

import json
import subprocess
import wave
from array import array
from pathlib import Path
from types import SimpleNamespace

import pytest

from pandrator.logic.dubbing import crispasr
from pandrator.logic.dubbing.recording_pieces import (
    PieceRule,
    detected_speech,
    plan_pieces,
    write_pieces,
)

RULE = PieceRule(pause_seconds=1.5, longest_seconds=28.0)


def _speech(*lengths_and_pauses: tuple[float, float]) -> list[tuple[float, float]]:
    """Stretches of speech from pairs of their length and the pause after them."""
    spans, at = [], 0.0
    for length, pause in lengths_and_pauses:
        spans.append((round(at, 3), round(at + length, 3)))
        at += length + pause
    return spans


def test_a_recording_is_cut_at_every_long_pause():
    speech = _speech((4, 0.4), (5, 1.5), (3, 0.9), (6, 2.0), (2, 0))
    assert plan_pieces(speech, RULE) == [(0, 9.4), (10.9, 20.8), (22.8, 24.8)]


@pytest.mark.parametrize("end", [2.4, 2.43, 2.47, 9.99])
def test_a_pause_as_long_as_asked_for_is_a_cut_wherever_it_stands(end):
    after = round(end + 0.7, 2)
    speech = [(0.1, end), (after, after + 3)]
    assert plan_pieces(speech, PieceRule(0.7, 28.0)) == speech
    assert plan_pieces(speech, PieceRule(0.71, 28.0)) == [(0.1, after + 3)]


def test_a_long_piece_is_cut_at_its_longest_pause_until_it_fits():
    speech = _speech(*[(4.6, 0.4 if index != 7 else 1.2) for index in range(20)])
    pieces = plan_pieces(speech, RULE)
    assert max(end - start for start, end in pieces) <= 28
    assert (speech[7][1], speech[8][0]) in [
        (one[1], other[0]) for one, other in zip(pieces, pieces[1:], strict=False)
    ]
    # Nothing that was said is left out, and nothing is heard twice.
    assert [
        span for start, end in pieces for span in speech if start <= span[0] and span[1] <= end
    ] == speech


def test_a_pause_near_the_edge_does_not_leave_a_scrap():
    speech = _speech((1, 1.4), (14, 0.5), (15, 0))
    assert plan_pieces(speech, RULE)[0] == (0, 16.4)


def test_speech_without_a_pause_is_cut_at_its_quietest_spot(tmp_path):
    rate, loud = 16000, 8000
    samples = array("h", [loud if index % 2 else -loud for index in range(40 * rate)])
    samples[int(22.0 * rate) : int(22.4 * rate)] = array("h", [40] * int(0.4 * rate))
    recording = tmp_path / "speech.wav"
    with wave.open(str(recording), "wb") as writer:
        writer.setparams((1, 2, rate, 0, "NONE", ""))
        writer.writeframes(samples.tobytes())
    first, second = plan_pieces([(0.0, 40.0)], RULE, recording)
    assert first[1] == second[0] and 22.0 <= first[1] <= 22.4
    assert (first[0], second[1]) == (0.0, 40.0)
    # A file that cannot be looked into is left to the engine.
    assert plan_pieces([(0.0, 40.0)], RULE, tmp_path / "missing.wav") == [(0.0, 40.0)]


def test_a_long_recording_is_planned_quickly():
    speech = _speech(*[(2.5, 0.31 + index % 7 / 10) for index in range(12_000)])
    pieces = plan_pieces(speech, RULE)
    assert max(end - start for start, end in pieces) <= 28


def test_the_pauses_are_read_from_what_the_engine_prints():
    log = (
        "whisper_vad_segments_from_probs: VAD segment 0: start = 0.13, end = 1.28 (duration: 1.15)"
        "\nwhisper_vad_segments_from_probs: VAD segment 1: start = 2.53, end = 9.25 (duration: 6.72)"
    )
    assert detected_speech(log) == [(0.13, 1.28), (2.53, 9.25)]


def test_a_detector_that_prints_nothing_is_read_from_its_file(tmp_path):
    exported = tmp_path / "speech.json"
    assert detected_speech("", exported) == []
    write_pieces(exported, [(0.13, 9.25), (11.5, 14.0)], RULE)
    assert detected_speech("", exported) == [(0.13, 9.25), (11.5, 14.0)]
    exported.write_text("nothing of use", encoding="utf-8")
    assert detected_speech("", exported) == []


def test_nothing_is_lost_where_the_engine_distrusts_its_detector(tmp_path):
    """It then writes the whole recording, though it had printed the little it found."""
    exported = tmp_path / "speech.json"
    log = (
        "VAD segment 0: start = 4.10, end = 5.30 (duration: 1.20)\n"
        "VAD segment 1: start = 60.00, end = 61.00 (duration: 1.00)\n"
    )
    whole = [(at, min(at + 30, 250)) for at in range(0, 250, 30)]
    write_pieces(exported, whole, RULE)
    assert detected_speech(log, exported) == whole
    pieces = plan_pieces(detected_speech(log, exported), PieceRule(1.5, 120.0))
    assert (pieces[0][0], pieces[-1][1]) == (0, 250)
    assert all(before[1] == after[0] for before, after in zip(pieces, pieces[1:], strict=False))
    # Short pauses that the file has joined are no reason to distrust what was printed.
    write_pieces(exported, [(4.1, 5.3), (60.0, 62.5)], RULE)
    assert detected_speech(log, exported) == [(4.1, 5.3), (60.0, 61.0)]


@pytest.mark.parametrize(
    ("engine", "settings", "expected"),
    [
        ("whisper", {}, PieceRule(1.5, 28.0)),
        ("parakeet", {}, PieceRule(1.5, 120.0)),
        # What somebody chose counts, within what the engine can hear at once.
        ("parakeet", {"stt_chunk_seconds": 60, "crispasr_vad_min_silence_ms": 2000}, (2.0, 60.0)),
        ("whisper", {"crispasr_vad_max_speech_seconds": 20}, PieceRule(1.5, 20.0)),
        ("whisper", {"stt_chunk_seconds": 300}, PieceRule(1.5, 28.0)),
        # These engines cut by themselves, or were told not to look for speech.
        ("qwen3", {}, None),
        ("moss", {"moss_vad_enabled": True}, None),
        ("whisper", {"crispasr_vad_enabled": False}, None),
    ],
)
def test_each_engine_has_its_own_pieces(engine, settings, expected):
    rule = crispasr.piece_rule(settings, crispasr.normalize_engine(engine))
    if isinstance(expected, tuple):
        expected = PieceRule(*expected)
    assert rule == expected


def _engine(tmp_path: Path, monkeypatch, log: bytes | Exception):
    """A stand-in for CrispASR that keeps the commands and the pieces it was given."""
    vad = tmp_path / "ggml-silero-v6.2.0.bin"
    model = tmp_path / "model.bin"
    for path in (vad, model):
        path.write_bytes(b"model")
    monkeypatch.setattr(crispasr, "_prefetch_windows_vad_model", lambda *_a, **_k: vad)
    monkeypatch.setattr(crispasr, "resolve_executable", lambda *_a, **_k: "crispasr")
    seen = SimpleNamespace(commands=[], pieces=None)

    def run(command, **_options):
        seen.commands.append(command)
        if "--vad-export-raw" in command:
            if isinstance(log, Exception):
                raise log
            return SimpleNamespace(stdout=b"", stderr=log)
        if "--vad-import" in command:
            seen.pieces = json.loads(
                Path(command[command.index("--vad-import") + 1]).read_text(encoding="utf-8")
            )["crispasr_vad"]
        base = command[command.index("-of") + 1]
        Path(f"{base}.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n", "utf-8")
        Path(f"{base}.json").write_text(
            json.dumps(
                {
                    "transcription": [
                        {
                            "offsets": {"from": 0, "to": 900},
                            "text": "Hello",
                            "words": [{"text": "Hello", "offsets": {"from": 0, "to": 900}}],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        return SimpleNamespace(stdout=b"", stderr=b"")

    def transcribe(engine: str):
        return crispasr.transcribe(
            tmp_path / "audio.wav",
            session_dir=tmp_path / "session",
            output_name="recording",
            settings={"stt_engine": engine, "stt_language": "en"},
            model_path=model,
            run_func=run,
        )

    return transcribe, seen


@pytest.mark.parametrize("engine", ["whisper", "parakeet"])
def test_the_engine_is_given_the_pieces_and_nothing_that_undoes_them(
    tmp_path, monkeypatch, engine
):
    log = b"VAD segment 0: start = 0.50, end = 9.00\nVAD segment 1: start = 11.00, end = 20.00\n"
    transcribe, seen = _engine(tmp_path, monkeypatch, log)
    transcribe(engine)
    detector, engine_command = seen.commands
    assert detector[detector.index("--vad-min-silence-duration-ms") + 1] == "300"
    assert seen.pieces["kind"] == "chunks" and seen.pieces["num_slices"] == 2
    assert [(item["t0_cs"], item["t1_cs"]) for item in seen.pieces["slices"]] == [
        (50, 900),
        (1100, 2000),
    ]
    assert not {"--vad", "--chunk-seconds", "--chunk-overlap"} & set(engine_command)
    assert sorted(path.name for path in (tmp_path / "session").iterdir()) == [
        "recording.srt",
        "recording_words.json",
    ]


def test_an_export_with_another_ending_is_found(tmp_path, monkeypatch):
    def run(command, **_options):
        named = command[command.index("--vad-export-raw") + 1]
        write_pieces(Path(f"{named}.json"), [(0.5, 9.0)], RULE)
        return SimpleNamespace(stdout=b"", stderr=b"")

    vad = tmp_path / "vad.bin"
    vad.write_bytes(b"model")
    monkeypatch.setattr(crispasr, "resolve_executable", lambda *_a, **_k: "crispasr")
    found = crispasr.detect_speech(
        tmp_path / "audio.wav", {}, folder=tmp_path, run_func=run, vad_model_path=vad
    )
    assert found == [(0.5, 9.0)]


@pytest.mark.parametrize(
    "log", [b"", subprocess.CalledProcessError(1, "crispasr", stderr=b"no detector")]
)
def test_without_pauses_the_engine_cuts_as_before(tmp_path, monkeypatch, log):
    transcribe, seen = _engine(tmp_path, monkeypatch, log)
    transcribe("whisper")
    assert "--vad" in seen.commands[-1] and "--vad-import" not in seen.commands[-1]


def test_the_pieces_are_written_as_the_engine_reads_them(tmp_path):
    path = tmp_path / "pieces.json"
    write_pieces(path, [(0.13, 9.4)], RULE)
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "crispasr_vad": {
            "version": 1,
            "kind": "chunks",
            "sample_rate": 16000,
            "chunk_cs": 2800,
            "num_slices": 1,
            "slices": [{"start": 2080, "end": 150400, "t0_cs": 13, "t1_cs": 940}],
        }
    }
