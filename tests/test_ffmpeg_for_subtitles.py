"""Which FFmpeg draws subtitles into a picture."""

import sys
from types import SimpleNamespace
from unittest import mock

import pytest

from pandrator.logic import ffmpeg_subtitles


@pytest.fixture
def windows(monkeypatch):
    """The environment's FFmpeg has no libass, as conda-forge builds it for Windows."""
    monkeypatch.setattr(ffmpeg_subtitles.os, "name", "nt")
    monkeypatch.setattr(ffmpeg_subtitles, "BUNDLED_FFMPEG_CANDIDATES", ())
    monkeypatch.delenv("PANDRATOR_FFMPEG_EXE", raising=False)
    monkeypatch.setattr(ffmpeg_subtitles.shutil, "which", lambda name: "/env/ffmpeg")
    monkeypatch.setattr(
        ffmpeg_subtitles.subprocess,
        "run",
        lambda *_args, **_options: SimpleNamespace(returncode=0, stdout="/path/ffmpeg\n"),
    )
    monkeypatch.setattr(
        ffmpeg_subtitles,
        "_ffmpeg_supports_subtitles_filter",
        lambda executable: executable != "/env/ffmpeg",
    )


def test_windows_burns_subtitles_with_the_packaged_ffmpeg(windows):
    package = SimpleNamespace(get_ffmpeg_exe=lambda: "/package/ffmpeg9")
    with mock.patch.dict(sys.modules, {"imageio_ffmpeg": package}):
        assert ffmpeg_subtitles.resolve_ffmpeg_for_burned_subtitles() == "/package/ffmpeg9"


def test_a_package_without_its_program_leaves_the_one_on_the_path(windows):
    def missing():
        raise RuntimeError("No ffmpeg exe could be found.")

    with mock.patch.dict(sys.modules, {"imageio_ffmpeg": SimpleNamespace(get_ffmpeg_exe=missing)}):
        assert ffmpeg_subtitles.resolve_ffmpeg_for_burned_subtitles() == "/path/ffmpeg"


def test_a_program_that_did_not_answer_is_asked_again_later_and_not_each_time(monkeypatch):
    asked = []

    def run(command, **_options):
        asked.append(command[0])
        if len(asked) == 1:
            raise ffmpeg_subtitles.subprocess.TimeoutExpired(command, 30)
        return SimpleNamespace(returncode=0, stdout="Filter subtitles")

    now = [1000.0]
    monkeypatch.setattr(ffmpeg_subtitles.subprocess, "run", run)
    monkeypatch.setattr(ffmpeg_subtitles.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(ffmpeg_subtitles, "_FFMPEG_SUBTITLES_SUPPORT_CACHE", {})
    monkeypatch.setattr(ffmpeg_subtitles, "_ASK_AGAIN_AT", {})
    answers = []
    for passed in (0, 30, ffmpeg_subtitles._ASK_AGAIN_AFTER_SECONDS):
        now[0] += passed
        answers.append(ffmpeg_subtitles._ffmpeg_supports_subtitles_filter("/slow/ffmpeg"))
    assert answers == [False, False, True]
    assert len(asked) == 2
