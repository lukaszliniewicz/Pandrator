"""Export names, cast PCM quality and steady named job progress."""

from __future__ import annotations

import re
import threading
import wave
from pathlib import Path

import pytest

from pandrator.logic.dubbing.languages import normalize_language_code
from pandrator.logic.media.audio_assembly import highest_pcm_format
from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.artifacts.artifacts import ArtifactService
from pandrator.web.db.models import Artifact, SessionRecord
from pandrator.web.exports.export_names import export_file_stem
from pandrator.web.exports.step_progress import StepProgress, heartbeat_progress
from pandrator.web.subtitles.export_contract import assembled_format_refusal


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Łódź — opowieść", "Łódź_—_opowieść"),
        ("Der Prozeß", "Der_Prozeß"),
        ("Война и мир", "Война_и_мир"),
        ("日本語の本", "日本語の本"),
        ("CON", "_CON"),
        ('a/b<c>:d"e\\f|g?h*i', "abcdefghi"),
        ("x" * 300, "x" * 80),
        ("हिन्दी की किताब", "हिन्दी_की_किताब"),
    ],
)
def test_export_name_keeps_letters_and_stays_within_byte_limit(name, expected):
    stem = export_file_stem(name, "storage-key")

    assert stem == expected
    assert len(stem.encode("utf-8")) <= 180
    assert not stem.endswith((".", " "))
    assert stem.upper() not in {"CON", "PRN", "AUX", "NUL"}


def test_export_name_cuts_at_a_whole_utf8_character():
    stem = export_file_stem("日" * 100, "storage-key")

    assert stem == "日" * 60
    assert len(stem.encode("utf-8")) == 180


def test_highest_pcm_format_takes_the_best_take_in_either_order(tmp_path):
    def take(name, rate, channels):
        path = tmp_path / name
        with wave.open(str(path), "wb") as output:
            output.setnchannels(channels)
            output.setsampwidth(2)
            output.setframerate(rate)
            output.writeframes(b"\x00\x00" * channels * 10)
        return path

    low = take("low.wav", 24000, 1)
    high = take("high.wav", 48000, 2)

    assert highest_pcm_format([low, high]) == (48000, 2)
    assert highest_pcm_format([high, low]) == (48000, 2)


def test_step_progress_names_steps_without_going_backwards():
    seen: list[tuple[float, str | None]] = []

    def progress(value, detail):
        seen.append((value, detail))

    step = StepProgress(progress, value=0.1, step=0.01)
    with heartbeat_progress(step, "Measuring the loudness", ceiling=0.3, interval=0.01):
        import time

        time.sleep(0.04)
    step(0.4, "Mixing")
    step(0.2, "Stale earlier step")
    step(0.6, "Encoding the video")

    assert [detail for _value, detail in seen].count("Measuring the loudness") >= 2
    assert "Mixing" in [detail for _value, detail in seen]
    assert "Encoding the video" in [detail for _value, detail in seen]
    values = [value for value, _detail in seen]
    assert values == sorted(values)
    assert max(values) == 0.6


def test_assembled_format_refusal_uses_the_exact_sentence():
    artifact = type("Artifact", (), {"relative_path": "sessions/x/exports/narration.m4b"})()

    assert (
        assembled_format_refusal(artifact, "mp3")
        == "This narration was assembled as M4B. Assemble it again to export it as MP3."
    )
    assert assembled_format_refusal(artifact, "m4b") is None
    assert assembled_format_refusal(None, "mp3") is None


@pytest.mark.parametrize(
    "name",
    ["Łódź — opowieść", "Der Prozeß", "Война и мир", "日本語の本"],
)
def test_real_export_and_download_keep_unicode_letters(tmp_path, name):
    paths_root = tmp_path / str(abs(hash(name)))
    paths_root.mkdir()
    bootstrap = BootstrapTokenStore()
    token = bootstrap.issue()
    app = create_app(
        data_root=paths_root,
        testing=True,
        bootstrap_tokens=bootstrap,
        background_maintenance=False,
    )
    client = app.test_client()
    csrf = client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()["csrf_token"]
    headers = {"X-CSRF-Token": csrf}
    service = app.extensions["pandrator"]
    database = service["database"]
    try:
        session_id = client.post(
            "/api/v1/sessions",
            json={"name": name, "workflow_kind": "audiobook"},
            headers=headers,
        ).get_json()["id"]
        with database.session() as session:
            storage_key = session.get(SessionRecord, session_id).storage_key
        storage_dir = service["paths"].sessions / storage_key
        storage_dir.mkdir(parents=True, exist_ok=True)
        audio_path = storage_dir / "narration.wav"
        with wave.open(str(audio_path), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(24000)
            output.writeframes(b"\x00\x00" * 2400)
        artifacts = ArtifactService(database, service["paths"])
        artifacts.register(
            audio_path,
            kind="audio",
            role="assembled_audio",
            session_id=session_id,
            metadata={"duration_ms": 100},
        )
        result = service["workflow_handlers"].export(
            {
                "session_id": session_id,
                "settings": {},
                "display_subtitle_snapshot": None,
            },
            lambda *_args: None,
            threading.Event(),
        )
        assert len(result["artifact_ids"]) == 1
        artifact_id = result["artifact_ids"][0]
        with database.session() as session:
            relative = session.get(Artifact, artifact_id).relative_path
        expected_stem = export_file_stem(name, "storage-key")
        assert expected_stem in Path(relative).name
        download = client.get(f"/api/v1/artifacts/{artifact_id}/content", headers=headers)
        assert download.status_code == 200
        assert len(download.data) == audio_path.stat().st_size
    finally:
        database.dispose()


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Война и мир.mp4", "Война и мир.mp4"),
        ("../../etc/passwd", "passwd"),
        ("C:\\Users\\me\\book?.m4b", "book.m4b"),
        ("日" * 100 + ".srt", "日" * 78 + ".srt"),
        ("CON?.wav", "_CON.wav"),
        ("com¹.v2.wav", "_com¹.v2.wav"),
        ("a." + "x" * 400, "a." + "x" * 39),
        ("e<\u0301.txt", "\u00e9.txt"),
    ],
)
def test_an_assistant_saves_a_file_under_its_own_name(name, expected):
    from pandrator_mcp.tools.e2e import _safe_filename

    assert _safe_filename(name) == expected
    assert _safe_filename(expected) == expected


def test_the_name_of_a_name_is_that_name():
    from pandrator.logic.file_names import safe_file_stem

    once = safe_file_stem("e<\u0301te\u0301", max_bytes=80, empty="x")
    assert once == "\u00e9t\u00e9"
    assert safe_file_stem(once, max_bytes=80, empty="x") == once


def test_a_cancelled_export_stops_between_two_recordings(tmp_path):
    import threading

    from pandrator.logic.media.audio_assembly import AudioAssemblyCancelled

    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(AudioAssemblyCancelled):
        highest_pcm_format([tmp_path / "never-read.wav"], cancel_event=cancelled)


def test_a_step_waits_for_the_sign_of_life_before_it():
    import threading

    seen = []
    entered, let_go = threading.Event(), threading.Event()

    def progress(value, _detail):
        if value < 0.5:
            entered.set()
            assert let_go.wait(30)
        seen.append(value)

    step = StepProgress(progress, value=0.1, step=0.01)
    first = threading.Thread(target=lambda: step.beat("Measuring", ceiling=0.3))
    first.start()
    assert entered.wait(30)
    second = threading.Thread(target=lambda: step(0.6, "Encoding"))
    second.start()
    second.join(0.2)
    assert second.is_alive()
    let_go.set()
    first.join(30)
    second.join(30)
    assert seen == sorted(seen) and len(seen) == 2


def test_the_assistants_package_stands_on_its_own():
    import pandrator_mcp

    root = Path(pandrator_mcp.__file__).parent
    imports = re.compile(r"^\s*(?:from|import) pandrator(?:\.|\s)", re.MULTILINE)

    assert [
        str(path) for path in root.rglob("*.py") if imports.search(path.read_text("utf-8"))
    ] == []


@pytest.mark.parametrize(
    ("code", "expected"),
    [("ger", "de"), ("fre", "fr"), ("rum", "ro"), ("cze", "cs"), ("deu", "de"), ("", "und")],
)
def test_both_three_letter_codes_name_the_language(code, expected):
    assert normalize_language_code(code) == expected
