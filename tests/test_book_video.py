"""Measured fitting, safe ASS data and owned, cancellable video command contracts."""

import re
import subprocess
import threading
from pathlib import Path
from unittest import mock

import pytest

from pandrator.logic import book_video
from pandrator.logic.book_cues import BookCue
from pandrator.logic.cancellable_process import ProcessCancelled
from pandrator.logic.ffprobe_answer import read_ffprobe_json


@pytest.fixture
def layout():
    try:
        return book_video.prepare_book_layout({}, "A short passage.", "en")
    except ValueError as error:
        pytest.skip(f"A system font is required: {error}")


def test_layout_measures_real_glyph_advances_and_whole_words(layout):
    lines = layout.fit_lines("A long passage with a comfortable amount of text. " * 2)
    assert lines and all(layout._font.getlength(line) <= layout.content_width for line in lines)
    assert layout.fit_lines("oversized" * 100) is None
    assert layout.fit_lines("One.\nTwo.") == ("One.", "Two.")


def test_ass_has_fixed_resolution_alignment_and_escaped_text(tmp_path, layout):
    text = r"Data {\pos(1,1)} is not an override."
    path = tmp_path / "book.ass"
    book_video.write_book_ass(
        [BookCue(0, 5000, text, (text,), "A chapter")], path, {}, layout, "Book"
    )
    content = path.read_text()
    assert "PlayResX: 1920" in content and "WrapStyle: 2" in content
    assert r"\{\\pos(1,1)\}" in content
    assert "Heading" in content and "A chapter" in content


@pytest.mark.parametrize(
    ("settings", "body_size", "heading_size"),
    [
        ({}, 80, 44),
        ({"book_resolution": "720p"}, 53, 29),
        ({"book_font_size": 60, "book_heading_font_size": 38}, 60, 38),
    ],
)
def test_heading_size_is_independent_and_scales_with_resolution(
    tmp_path, layout, settings, body_size, heading_size
):
    measured = book_video.prepare_book_layout(
        {**settings, "book_font_path": str(layout.font_path)}, "Text", "en"
    )
    path = tmp_path / "sized.ass"
    book_video.write_book_ass(
        [BookCue(0, 5000, "Text", ("Text",))], path, settings, measured, "Book title"
    )
    styles = {
        fields[0].removeprefix("Style: "): int(fields[2])
        for line in path.read_text().splitlines()
        if line.startswith("Style: ")
        for fields in [line.split(",")]
    }
    assert styles == {"Reading": body_size, "Heading": heading_size}


def test_render_uses_audio_range_synthetic_background_and_same_ass(tmp_path, layout):
    audio, destination = tmp_path / "audio.wav", tmp_path / "book.mp4"
    command = []

    def capture(arguments, **options):
        command.extend(arguments)
        assert options["cancel_event"] is event
        subtitle_filter = arguments[arguments.index("-vf") + 1]
        assert "subtitles=filename=" in subtitle_filter and "fontsdir=" in subtitle_filter
        assert any(path.name == "passages.ass" for path in tmp_path.rglob("*.ass"))

    event = threading.Event()
    with (
        mock.patch(
            "pandrator.logic.ffmpeg_subtitles.resolve_ffmpeg_for_burned_subtitles",
            return_value="ffmpeg",
        ),
        mock.patch.object(book_video, "run_cancellable", side_effect=capture),
    ):
        book_video.render_book_video(
            audio,
            [BookCue(0, 1000, "Text", ("Text",))],
            destination,
            {},
            layout=layout,
            title="Book",
            start_ms=2500,
            duration_ms=1000,
            progress=lambda *_: None,
            cancel_event=event,
        )
    assert command[command.index("-ss") + 1] == "2.500"
    assert command[command.index("-t") + 1] == "1.000"
    assert command[command.index("-pix_fmt") + 1] == "yuv420p"
    assert "libx264" in command and "aac" in command
    assert not list(tmp_path.glob(".work-book-video-*"))


def test_render_in_a_folder_with_an_apostrophe_uses_real_ffmpeg(tmp_path, layout):
    import shutil
    import subprocess
    import wave

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and FFprobe are required")
    root = tmp_path / "Mary O'Brien's books"
    root.mkdir()
    audio, destination = root / "audio.wav", root / "book.mp4"
    with wave.open(str(audio), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(22050)
        output.writeframes(b"\x00\x00" * 22050)
    book_video.render_book_video(
        audio,
        [BookCue(0, 1000, "Text", ("Text",))],
        destination,
        {},
        layout=layout,
        title="Mary's book",
        start_ms=0,
        duration_ms=1000,
        progress=lambda *_: None,
        cancel_event=threading.Event(),
    )
    assert destination.is_file() and destination.stat().st_size > 0
    probe = subprocess.run(
        [
            shutil.which("ffprobe"),
            "-v",
            "error",
            "-show_streams",
            "-of",
            "json",
            str(destination),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    streams = read_ffprobe_json(probe.stdout)["streams"]
    assert any(stream.get("codec_type") == "video" for stream in streams)


def test_render_cancellation_reaps_only_owned_process(tmp_path, layout):
    with (
        mock.patch(
            "pandrator.logic.ffmpeg_subtitles.resolve_ffmpeg_for_burned_subtitles",
            return_value="ffmpeg",
        ),
        mock.patch.object(book_video, "run_cancellable", side_effect=ProcessCancelled("cancel")),
    ):
        with pytest.raises(InterruptedError):
            book_video.render_book_video(
                Path("audio.wav"),
                [BookCue(0, 1000, "Text")],
                tmp_path / "book.mp4",
                {},
                layout=layout,
                title="",
                start_ms=0,
                duration_ms=1000,
                progress=lambda *_: None,
                cancel_event=threading.Event(),
            )
    assert not list(tmp_path.glob(".work-book-video-*"))


def test_the_font_is_read_as_fontconfig_writes_it_on_windows_too(tmp_path):
    font = tmp_path / "my-font, bold.ttc"
    font.write_bytes(b"")
    escaped = re.sub(r"([:,-])", r"\\\1", font.as_posix())
    calls = []

    def answer(arguments, **_options):
        calls.append(arguments)
        return mock.Mock(stdout=f"Yu\\-Gothic,游ゴシック:file={escaped}:index=65538\n")

    with (
        mock.patch.object(book_video.shutil, "which", return_value="fc-match"),
        mock.patch.object(book_video.subprocess, "run", side_effect=answer),
    ):
        assert book_video._font_choice({}, "ja") == (font, 65538, "Yu-Gothic")
    # fc-match reads no options on Windows, it takes them for names of fonts.
    assert not [part for part in calls[0][1:] if part.startswith("-")]


@pytest.mark.parametrize(
    "answer",
    [
        {"return_value": mock.Mock(stdout="\n")},
        # The first look at the fonts of a slow computer, and a broken installation.
        {"side_effect": subprocess.TimeoutExpired("fc-match", 120)},
        {"side_effect": subprocess.CalledProcessError(1, "fc-match")},
        {"side_effect": PermissionError(13, "Access is denied")},
    ],
    ids=["nothing", "too slow", "failed", "refused"],
)
def test_a_matcher_without_an_answer_leaves_the_usual_fonts(answer):
    with (
        mock.patch.object(book_video.shutil, "which", return_value="fc-match"),
        mock.patch.object(book_video.subprocess, "run", **answer),
        mock.patch.object(book_video.Path, "is_file", lambda path: path.name == "arial.ttf"),
    ):
        assert book_video._font_choice({}, "ja") == (Path("C:/Windows/Fonts/arial.ttf"), 0, "")


def test_a_cancelled_export_does_not_wait_for_the_fonts():
    cancelled = threading.Event()
    cancelled.set()
    with (
        mock.patch.object(book_video.shutil, "which", return_value="fc-match"),
        pytest.raises(ProcessCancelled),
    ):
        book_video.prepare_book_layout({}, "A short passage.", "en", cancel_event=cancelled)


@pytest.mark.parametrize(
    ("language", "text", "fontconfig_language"),
    [
        ("zh", "今天天气很好。", "zh-cn"),
        ("zh-CN", "今天天气很好。", "zh-cn"),
        ("zh-TW", "今天天氣很好。", "zh-tw"),
        ("ja", "今日はいい天気です。", "ja"),
        ("ko", "오늘 날씨 좋다", "ko"),
    ],
)
def test_cjk_languages_use_the_matching_fontconfig_face(language, text, fontconfig_language):
    import shutil
    import subprocess

    if shutil.which("fc-match") is None:
        pytest.skip("fontconfig is not installed")
    probe = subprocess.run(
        ["fc-match", "-f", "%{family[0]}\t%{index}", f":lang={fontconfig_language}"],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout.strip()
    family, _separator, index_text = probe.partition("\t")
    if "CJK" not in family:
        pytest.skip(f"a CJK font for {fontconfig_language} is not installed")
    layout = book_video.prepare_book_layout({}, text, language)
    assert layout.font_family == family
    assert int(index_text) & 0xFFFF == layout.font_index
    assert layout.fit_lines(text)
