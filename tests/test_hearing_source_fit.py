"""Every accepted media type is usable for transcription and readable locally."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from pandrator.logic.dubbing import (
    cloud_stt,
    crispasr,
    qwen_asr,
    stt_language_detection,
    stt_languages,
)
from pandrator.logic.dubbing.stt_routing import resolve_stt_route
from pandrator.logic.media_input_policy import (
    LOCAL_MEDIA_DEMUXERS,
    LOCAL_MEDIA_INPUT_OPTIONS,
)
from pandrator.logic.source_media import (
    MEDIA_SOURCE_EXTENSIONS,
    VIDEO_SOURCE_EXTENSIONS,
)
from pandrator.web.artifacts.source_resolution import classify_source
from pandrator.web.settings.workflow_stages import usable_input

_DEMUXER_FOR_EXTENSION = {
    ".3gp": "mov",
    ".aac": "aac",
    ".aif": "aiff",
    ".aiff": "aiff",
    ".amr": "amr",
    ".avi": "avi",
    ".flac": "flac",
    ".flv": "flv",
    ".m2ts": "mpegts",
    ".m4a": "mov",
    ".m4v": "mov",
    ".mka": "matroska",
    ".mkv": "matroska",
    ".mov": "mov",
    ".mp3": "mp3",
    ".mp4": "mov",
    ".mpeg": "mpeg",
    ".mpg": "mpeg",
    ".oga": "ogg",
    ".ogg": "ogg",
    ".opus": "ogg",
    ".ts": "mpegts",
    ".wav": "wav",
    ".webm": "webm",
    ".wma": "asf",
    ".wmv": "asf",
    ".ogv": "ogg",
}


def test_every_accepted_source_type_is_usable_and_readable():
    demuxers = set(LOCAL_MEDIA_DEMUXERS.split(","))
    assert set(_DEMUXER_FOR_EXTENSION) == set(MEDIA_SOURCE_EXTENSIONS)

    for extension in sorted(MEDIA_SOURCE_EXTENSIONS):
        mime = "video/mp4" if extension in VIDEO_SOURCE_EXTENSIONS else "audio/mpeg"
        name = f"recording{extension}"
        artifact = SimpleNamespace(
            role="upload",
            relative_path=name,
            kind="",
            mime_type=mime,
            metadata_json={"original_filename": name},
        )
        expected = "video" if extension in VIDEO_SOURCE_EXTENSIONS else "audio"
        assert classify_source(name=name, kind="", mime_type=mime) == expected
        assert usable_input(SimpleNamespace(key="transcribe"), artifact, "subtitles")
        assert _DEMUXER_FOR_EXTENSION[extension] in demuxers


@pytest.mark.parametrize(
    ("name", "mime"),
    [
        ("a.mpg", "video/mpeg"),
        ("a.ts", "video/mp2t"),
        ("a.m2ts", "video/mp2t"),
        ("a.wmv", "video/x-ms-wmv"),
        ("a.flv", "video/x-flv"),
        ("a.3gp", "video/3gpp"),
        ("a.ogv", "video/ogg"),
        ("a.wma", "audio/x-ms-wma"),
        ("a.aiff", "audio/aiff"),
        ("a.oga", "audio/ogg"),
        ("a.amr", "audio/amr"),
        ("a.mp4", "video/mp4"),
    ],
)
def test_browser_upload_types_are_usable_for_transcription(name, mime):
    artifact = SimpleNamespace(
        role="upload",
        relative_path=name,
        kind="",
        mime_type=mime,
        metadata_json={"original_filename": name},
    )
    assert classify_source(name=name, kind="", mime_type=mime) in {"video", "audio"}
    assert usable_input(SimpleNamespace(key="transcribe"), artifact, "subtitles")


@pytest.mark.parametrize(
    "extension,make_args",
    [
        (
            ".flv",
            [
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=1",
                "-f",
                "lavfi",
                "-i",
                "color=c=blue:s=32x32:r=5:d=1",
                "-shortest",
                "-c:v",
                "flv1",
                "-c:a",
                "libmp3lame",
            ],
        ),
        (
            ".amr",
            [
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=1",
                "-ar",
                "8000",
                "-ac",
                "1",
                "-c:a",
                "amr_nb",
            ],
        ),
    ],
)
def test_installed_ffmpeg_reads_flv_and_amr_samples(extension, make_args):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg is not installed")
    with tempfile.TemporaryDirectory() as directory:
        sample = Path(directory) / f"sample{extension}"
        created = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", *make_args, "-y", str(sample)],
            capture_output=True,
        )
        if created.returncode != 0:
            pytest.skip("this FFmpeg build cannot create the sample")
        read = subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                *LOCAL_MEDIA_INPUT_OPTIONS,
                "-i",
                str(sample),
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
        )
        assert read.returncode == 0, read.stderr.decode("utf-8", errors="replace")


@pytest.mark.parametrize(
    ("language", "engine_family", "expected"),
    [
        ("no", "azure", "nb"),
        ("no-NO", "azure", "nb"),
        ("tl", "azure", "fil"),
        ("tl", "qwen3", "fil"),
        ("fil", "whisper", "tl"),
        ("nb", "whisper", "no"),
        ("en", "azure", "en"),
        ("auto", "azure", "auto"),
    ],
)
def test_one_alias_table_per_engine_family(language, engine_family, expected):
    assert stt_languages.alias_stt_language(language, engine_family) == expected


def test_norwegian_and_filipino_work_through_each_engine_family():
    assert cloud_stt._language_locale("no").startswith("nb")
    assert cloud_stt._language_locale("no-NO") == "nb"
    v2_profile = cloud_stt.get_stt_provider_profile("azure_mai_transcribe_2_5")
    assert cloud_stt._language_locale("no", profile=v2_profile) == "nb"
    assert cloud_stt._language_locale("tl", profile=v2_profile) == "fil"
    assert cloud_stt._language_locale("fil", profile=v2_profile) == "fil"

    whisper = crispasr.build_command(
        "audio.wav",
        "output",
        {"stt_engine": "whisper", "stt_language": "fil"},
        executable="crispasr-test",
    )
    assert whisper[whisper.index("-l") + 1] == "tl"
    assert (
        crispasr.build_command(
            "audio.wav",
            "output",
            {"stt_engine": "whisper", "stt_language": "no"},
            executable="crispasr-test",
        )[whisper.index("-l") + 1]
        == "no"
    )
    assert qwen_asr.normalize_qwen_asr_language("tl") == "fil"
    assert qwen_asr.normalize_qwen_asr_language("fil") == "fil"

    statuses = {engine: {"runtime_usable": True} for engine in ("parakeet", "qwen3", "whisper")}
    routes = {
        language: resolve_stt_route(
            {"stt_engine": "auto", "stt_language": language},
            runtime_statuses=statuses,
        )
        for language in ("no", "nb", "tl", "fil")
    }
    assert all(route.engine in statuses for route in routes.values())


@pytest.mark.parametrize(
    ("used", "heard", "warns"),
    [
        ("en", "de", True),
        ("pt-br", "pt", False),
        ("zh-cn", "zh", False),
        ("no", "nn", False),
        ("fil", "tl", False),
        ("hr", "sr", False),
    ],
)
def test_a_language_warning_needs_another_language(used, heard, warns):
    windows = [
        stt_language_detection.WindowLanguageDetection(
            start_ms=index * 1000, end_ms=index * 1000 + 900, language=heard, confidence=0.98
        )
        for index in range(4)
    ]

    message = stt_language_detection.summarize_language_check(windows, used=used)["message"]

    assert bool(message) is warns
