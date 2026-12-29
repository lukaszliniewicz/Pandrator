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
        ffmpeg_subtitles.subprocess, "run",
        lambda *_args, **_options: SimpleNamespace(returncode=0, stdout="/path/ffmpeg\n"),
    )
    monkeypatch.setattr(
        ffmpeg_subtitles, "_ffmpeg_supports_subtitles_filter",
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
