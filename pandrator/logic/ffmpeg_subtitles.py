import importlib
import os
import shutil
import subprocess
import time

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
BUNDLED_FFMPEG_CANDIDATES = (
    os.path.join(PROJECT_ROOT, "bin", "ffmpeg.exe"),
    os.path.join(PROJECT_ROOT, "bin", "ffmpeg"),
)

_FFMPEG_SUBTITLES_SUPPORT_CACHE: dict[str, bool] = {}
# Programs that did not answer in time, and when it is worth asking them again.
_ASK_AGAIN_AT: dict[str, float] = {}
_ASK_AGAIN_AFTER_SECONDS = 600


def _normalize_executable_cache_key(executable: str) -> str:
    normalized = str(executable or "").strip()
    if not normalized:
        return ""

    expanded = os.path.expandvars(os.path.expanduser(normalized))
    resolved = shutil.which(expanded) if not os.path.isabs(expanded) else expanded
    final_path = resolved or expanded
    return os.path.normcase(os.path.abspath(final_path))


def _ffmpeg_supports_subtitles_filter(ffmpeg_executable: str) -> bool:
    cache_key = _normalize_executable_cache_key(ffmpeg_executable)
    if not cache_key:
        return False

    cached = _FFMPEG_SUBTITLES_SUPPORT_CACHE.get(cache_key)
    if cached is not None:
        return cached
    if time.monotonic() < _ASK_AGAIN_AT.get(cache_key, 0.0):
        return False

    supported = False
    try:
        probe = subprocess.run(
            [
                ffmpeg_executable,
                "-hide_banner",
                "-v",
                "error",
                "-h",
                "filter=subtitles",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        probe_output = str(probe.stdout or "")
        lowered_output = probe_output.lower()
        supported = (
            probe.returncode == 0
            and "unknown filter 'subtitles'" not in lowered_output
            and "no such filter" not in lowered_output
        )
    except subprocess.TimeoutExpired:
        # A slow start (a virus scanner, a network drive) says nothing about the program,
        # but an export must not wait for it every time while another one works.
        _ASK_AGAIN_AT[cache_key] = time.monotonic() + _ASK_AGAIN_AFTER_SECONDS
        return False
    except OSError:
        supported = False

    _FFMPEG_SUBTITLES_SUPPORT_CACHE[cache_key] = supported
    return supported


def _packaged_ffmpeg() -> str | None:
    """The FFmpeg of the ``imageio-ffmpeg`` package, installed on Windows only.

    conda-forge builds FFmpeg for Windows without libass, so the one everything
    else runs with cannot draw subtitles into a picture there.
    """

    try:
        return str(importlib.import_module("imageio_ffmpeg").get_ffmpeg_exe())
    except (ImportError, RuntimeError):
        return None


def _discover_ffmpeg_candidates() -> list[str]:
    candidates: list[str] = []

    explicit_ffmpeg = str(os.environ.get("PANDRATOR_FFMPEG_EXE") or "").strip()
    if explicit_ffmpeg:
        candidates.append(explicit_ffmpeg)

    for bundled_candidate in BUNDLED_FFMPEG_CANDIDATES:
        if os.path.isfile(bundled_candidate):
            candidates.append(bundled_candidate)

    default_ffmpeg = shutil.which("ffmpeg")
    if default_ffmpeg:
        candidates.append(default_ffmpeg)

    candidates.append("ffmpeg")

    if os.name == "nt":
        packaged_ffmpeg = _packaged_ffmpeg()
        if packaged_ffmpeg:
            candidates.append(packaged_ffmpeg)

        try:
            where_result = subprocess.run(
                ["where.exe", "ffmpeg"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                universal_newlines=True,
                encoding="utf-8",
                errors="replace",
            )
            if where_result.returncode == 0:
                for raw_line in str(where_result.stdout or "").splitlines():
                    candidate = raw_line.strip().strip('"')
                    if candidate:
                        candidates.append(candidate)
        except Exception:
            pass

    unique_candidates: list[str] = []
    seen_keys: set[str] = set()
    for candidate in candidates:
        cache_key = _normalize_executable_cache_key(candidate)
        if not cache_key or cache_key in seen_keys:
            continue
        seen_keys.add(cache_key)
        unique_candidates.append(candidate)

    return unique_candidates


def _resolve_ffmpeg_for_burned_subtitles() -> str | None:
    for candidate in _discover_ffmpeg_candidates():
        if _ffmpeg_supports_subtitles_filter(candidate):
            return candidate
    return None


def resolve_ffmpeg_for_burned_subtitles() -> str | None:
    """Return an FFmpeg build with libass subtitle-filter support, if available."""

    return _resolve_ffmpeg_for_burned_subtitles()
