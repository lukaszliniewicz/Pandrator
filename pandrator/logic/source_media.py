"""Shared source media extension helpers."""

from __future__ import annotations

TEXT_SOURCE_EXTENSIONS = frozenset({".txt", ".pdf", ".epub", ".docx", ".mobi"})
SUBTITLE_SOURCE_EXTENSIONS = frozenset({".srt"})
VIDEO_SOURCE_EXTENSIONS = frozenset({".mp4", ".mkv", ".webm", ".avi", ".mov"})
AUDIO_SOURCE_EXTENSIONS = frozenset(
    {
        ".aac",
        ".aif",
        ".aiff",
        ".flac",
        ".m4a",
        ".mka",
        ".mp3",
        ".ogg",
        ".opus",
        ".wav",
        ".wma",
    }
)

MEDIA_SOURCE_EXTENSIONS = VIDEO_SOURCE_EXTENSIONS | AUDIO_SOURCE_EXTENSIONS
DUBBING_SOURCE_EXTENSIONS = MEDIA_SOURCE_EXTENSIONS | SUBTITLE_SOURCE_EXTENSIONS
