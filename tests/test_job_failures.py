"""A cause goes in, a code and a sentence for the person come out."""

from __future__ import annotations

import errno
import shutil
import socket
import subprocess
import zipfile

import pytest
import requests

from pandrator.logic.dubbing import transcription
from pandrator.logic.job_failures import explain_job_failure, without_ffmpeg_banner
from pandrator.logic.tts_handler import TtsGenerationError
from pandrator.runtime import DataPaths
from pandrator.web.db.database import Database
from pandrator.web.jobs.job_registry import JobHandlerRegistry
from pandrator.web.jobs.jobs import JobQueue, Worker
from tests.web_test_support import prepare_web_test_data_root

BANNER = """ffmpeg version 8.1.2 Copyright (c) 2000-2026 the FFmpeg developers
  built with gcc 14.3.0 (conda-forge gcc 14.3.0-5)
  configuration: --prefix=/somewhere/long --enable-gpl
  libavutil      60.  8.100 / 60.  8.100
  libswresample   6.  1.100 /  6.  1.100
"""


def no_answer(host="127.0.0.1", port=None):
    if port is None:
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            port = taken.getsockname()[1]
    # A proxy of this computer would answer in the service's place.
    with requests.Session() as direct:
        direct.trust_env = False
        try:
            direct.post(f"http://{host}:{port}/v1/audio/speech", timeout=2)
        except requests.RequestException as error:
            return error, port
    raise AssertionError("Something answered.")


def caused(message, cause, kind=RuntimeError):
    try:
        raise kind(message) from cause
    except kind as error:
        return error


CASES = [
    (OSError(errno.ENOSPC, "No space left on device"), "disk_full", "no space left"),
    (
        caused("The export failed.", OSError(errno.ENOSPC, "No space left on device")),
        "disk_full",
        "Free some space",
    ),
    (
        FileNotFoundError(errno.ENOENT, "No such file or directory", "ffmpeg"),
        "ffmpeg_missing",
        "FFmpeg was not found",
    ),
    (
        FileNotFoundError(errno.ENOENT, "No such file", r"C:\tools\ffprobe.exe"),
        "ffmpeg_missing",
        "Repair Pandrator",
    ),
    (zipfile.BadZipFile("File is not a zip file"), "document_unreadable", "damaged"),
    (
        RuntimeError("FFmpeg failed: Output file does not contain any stream"),
        "no_audio_track",
        "no sound track",
    ),
    (
        subprocess.CalledProcessError(
            1, ["/env/bin/ffmpeg", "-i", "/private/a.mp4"], stderr=BANNER + "Invalid data found"
        ),
        "ffmpeg_failed",
        "FFmpeg stopped with an error:\nInvalid data found",
    ),
]


@pytest.mark.parametrize(("error", "code", "words"), CASES)
def test_known_causes(error, code, words):
    known = explain_job_failure(error)
    assert known is not None
    assert known.code == code
    assert words in known.message
    assert "configuration:" not in known.message


@pytest.mark.parametrize(
    "error",
    [
        ValueError("The chapter has no text."),
        FileNotFoundError(errno.ENOENT, "No such file or directory", "book.epub"),
        # A sentence of its own around FFmpeg's failure is kept.
        caused(
            "The cut could not be made.", subprocess.CalledProcessError(1, ["ffmpeg"], stderr="x")
        ),
        # The service answered: what it said is the reason.
        RuntimeError("Speech generation failed (Azure, HTTP 401) after 1 attempt(s): Key refused."),
        # Its answer may quote a connection of its own that failed.
        RuntimeError(
            "Speech generation failed (Gateway, HTTP 502) after 1 attempt(s): "
            "HTTPConnectionPool(host='localhost', port=8020): Connection refused"
        ),
        RuntimeError(
            "HTTPSConnectionPool(host='api.example.org', port=443): Read timed out. (read timeout=60)"
        ),
    ],
)
def test_everything_else_keeps_its_own_words(error):
    assert explain_job_failure(error) is None


class SpeechFailed(TtsGenerationError):
    def __init__(self, message):
        super().__init__(message, retryable=True)


def test_a_service_that_is_not_running():
    error, port = no_answer()
    plain = explain_job_failure(error)
    assert plain is not None
    assert plain.code == "service_unreachable"
    assert f"127.0.0.1:{port}" in plain.message
    assert "Max retries" not in plain.message

    speech = explain_job_failure(
        caused(f"Speech generation failed (XTTS) after 3 attempt(s): {error}", error, SpeechFailed)
    )
    assert speech is not None
    assert speech.message.startswith(f"XTTS does not answer at 127.0.0.1:{port}. Start it")


def test_an_address_on_the_internet_that_cannot_be_found():
    error, _port = no_answer("speech.example.invalid", 443)
    known = explain_job_failure(error)
    assert known is not None
    assert "speech.example.invalid" in known.message
    assert "internet connection" in known.message


def test_the_build_of_ffmpeg_is_not_a_reason():
    assert without_ffmpeg_banner(BANNER + "[mov] moov atom not found\n") == (
        "[mov] moov atom not found"
    )
    assert without_ffmpeg_banner("plain words") == "plain words"


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs FFmpeg")
def test_a_video_without_sound(tmp_path):
    video = tmp_path / "silent.mp4"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=d=1:s=64x64", str(video)],
        check=True,
    )
    with pytest.raises(transcription.ExternalToolError) as failed:
        transcription.extract_audio(video, tmp_path, "out")
    assert "configuration:" not in str(failed.value)
    known = explain_job_failure(failed.value)
    assert known is not None
    assert known.code == "no_audio_track"


class Refused(ValueError):
    code = "not_allowed_here"


@pytest.mark.parametrize(
    ("error", "code", "message"),
    [
        (
            zipfile.BadZipFile("File is not a zip file"),
            "document_unreadable",
            "The file could not be",
        ),
        (Refused("Output file does not contain any stream"), "not_allowed_here", "Output file"),
        (KeyError("chapter"), "KeyError", "'chapter'"),
    ],
)
def test_what_a_job_keeps(tmp_path, error, code, message):
    def fail(_payload, _progress, _cancel):
        raise error

    prepare_web_test_data_root(str(tmp_path))
    database = Database(DataPaths(tmp_path).database)
    try:
        queue = JobQueue(database)
        handlers = JobHandlerRegistry()
        handlers.register("noop", fail, domain="system")
        job = queue.enqueue("noop", {})
        Worker(queue, "worker", handlers).run_once()
        stored = queue.get(job.id)
        assert (stored.status, stored.error_code) == ("failed", code)
        assert stored.error_message.startswith(message)
    finally:
        database.dispose()
