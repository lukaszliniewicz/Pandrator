"""Shared source media extension helpers."""

from __future__ import annotations

TEXT_SOURCE_EXTENSIONS = frozenset({".txt", ".pdf", ".epub", ".docx", ".mobi"})
SUBTITLE_SOURCE_EXTENSIONS = frozenset({".srt"})
#: One set of media types for uploads, source classification and transcription.
#: Every entry is readable by the local FFmpeg whitelist in
#: ``pandrator.logic.media_input_policy``.
VIDEO_SOURCE_EXTENSIONS = frozenset(
    {
        ".3gp",
        ".avi",
        ".flv",
        ".m2ts",
        ".m4v",
        ".mkv",
        ".mov",
        ".mp4",
        ".mpeg",
        ".mpg",
        ".ogv",
        ".ts",
        ".webm",
        ".wmv",
    }
)
AUDIO_SOURCE_EXTENSIONS = frozenset(
    {
        ".aac",
        ".aif",
        ".aiff",
        ".amr",
        ".flac",
        ".m4a",
        ".mka",
        ".mp3",
        ".oga",
        ".ogg",
        ".opus",
        ".wav",
        ".wma",
    }
)

MEDIA_SOURCE_EXTENSIONS = VIDEO_SOURCE_EXTENSIONS | AUDIO_SOURCE_EXTENSIONS
DUBBING_SOURCE_EXTENSIONS = MEDIA_SOURCE_EXTENSIONS | SUBTITLE_SOURCE_EXTENSIONS
