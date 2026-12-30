"""Lazy NeMo text normalization for TTS input."""

import concurrent.futures
import logging
import multiprocessing
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable
from importlib import metadata

import regex

from . import text_pipeline_cache
from .preparation_control import PreparationStopped, raise_if_stopped

NEMO_TEXT_NORMALIZATION_LANGUAGES = frozenset(
    {
        "ar",
        "de",
        "en",
        "es",
        "fr",
        "hi",
        "hu",
        "hy",
        "it",
        "ja",
        "ko",
        "pt",
    }
)

NEMO_LANGUAGE_ALIASES = {
    "arabic": "ar",
    "english": "en",
    "en-gb": "en",
    "en-us": "en",
    "french": "fr",
    "fr-fr": "fr",
    "german": "de",
    "hindi": "hi",
    "hungarian": "hu",
    "italian": "it",
    "japanese": "ja",
    "korean": "ko",
    "portuguese": "pt",
    "pt-br": "pt",
    "spanish": "es",
    "german (v3)": "de",
    "english (v3)": "en",
    "english indic (v3)": "en",
    "spanish (v3)": "es",
    "french (v3)": "fr",
    "indic (v3)": "hi",
}

_LANGUAGE_NAMES = {
    "ar": "Arabic",
    "de": "German",
    "en": "English",
    "es": "Spanish",
    "fr": "French",
    "hi": "Hindi",
    "hu": "Hungarian",
    "hy": "Armenian",
    "it": "Italian",
    "ja": "Japanese",
    "ko": "Korean",
    "pt": "Portuguese",
}

_CHAPTER_MARKER = "[[Chapter]]"
# A chapter marker carries its whole title on one line; that line is the
# book's own wording and must not be rewritten by the reading rules.
_PROTECTED_BOUNDARY_RE = re.compile(r"(\[\[Chapter\]\][^\r\n]*|\r?\n+)")
_NON_WHITESPACE_RE = re.compile(r"\S+")
_INTERNAL_TOKEN_MARKUP_RE = re.compile(r"\b(?:tokens?|name|cardinal|ordinal|date|time)\s*\{")
_LEADING_APOSTROPHE_WORD_RE = re.compile(r"(?<!\w)(['’])([^\W\d_]+)")
_MAX_WORDS_PER_NORMALIZATION_UNIT = 300

_NORMALIZER_CACHE = {}
# A failure to load NeMo's grammars is remembered for a minute per language,
# not for the life of the process: a download that failed, or a cache another
# process was still writing, is tried again by a later text.
_FAILED_AT: dict[str, float] = {}
_RETRY_AFTER_S = 60.0
_NORMALIZER_LOCK = threading.RLock()
# Every option ``_create_normalizer`` and ``_call_normalizer`` pass that
# shapes NeMo's answer; the text pipeline cache keys on them.
_NORMALIZER_OPTIONS = {
    "input_case": "cased",
    "deterministic": True,
    "post_process": True,
    "punct_pre_process": False,
    "punct_post_process": False,
}

# Abbreviated units whose dot is part of the abbreviation, not a sentence end.
# English inch/pound/foot units and the metric units are language-specific so a
# dot in ordinary prose (including a lower-case next sentence) is never lost.
_INTERNATIONAL_MEASURE_UNITS = (
    "kg",
    "g",
    "mg",
    "cm",
    "mm",
    "km",
    "m",
    "ml",
    "l",
    "min",
    "sec",
    "hr",
    "hrs",
)
_MEASURE_UNITS: dict[str, tuple[str, ...]] = {
    "en": ("lbs", "oz", "ft", "in", "yd", "mi", "sq", "cu", *_INTERNATIONAL_MEASURE_UNITS),
    "de": ("std", "sek", "min", "stk", "mio", "mdb", *_INTERNATIONAL_MEASURE_UNITS),
    "es": ("seg", "min", "h", "km", "m", "cm", "mm", "kg", "g", "mg", "l", "ml"),
    "fr": ("sec", "min", "h", "km", "m", "cm", "mm", "kg", "g", "mg", "l", "ml"),
    "hi": ("मी", "सेमी", "किमी", "किग्रा", "ग्रा", "मिन", "सेक", *_INTERNATIONAL_MEASURE_UNITS),
    "hu": ("perc", "mp", "óra", "kg", "g", "cm", "mm", "km", "m", "l", "ml"),
    "it": ("sec", "min", "h", "km", "m", "cm", "mm", "kg", "g", "mg", "l", "ml"),
    "ja": ("cm", "mm", "km", "kg", "g", "mg", "ml", "l", "分", "秒", "時間"),
    "ko": ("cm", "mm", "km", "kg", "g", "mg", "ml", "l", "분", "초", "시간"),
    "pt": ("seg", "min", "h", "km", "m", "cm", "mm", "kg", "g", "mg", "l", "ml"),
    "ar": ("سم", "مم", "كم", "كجم", "جم", "د", "ث", *_INTERNATIONAL_MEASURE_UNITS),
    "hy": ("սմ", "մմ", "կմ", "կգ", "գ", "ր", "վ", *_INTERNATIONAL_MEASURE_UNITS),
}


def _measure_dot_pattern(language: str) -> regex.Pattern[str] | None:
    units = _MEASURE_UNITS.get(language)
    if not units:
        return None
    alternatives = "|".join(re.escape(unit) for unit in sorted(units, key=len, reverse=True))
    # Only a number followed by an abbreviated unit with a dot and either a
    # comma or a space plus a Unicode lower-case letter: the sentence is still
    # going on, so that dot belongs to the unit and not to a sentence end.
    return regex.compile(rf"(?<=\d)\s*(?i:{alternatives})\.(?=\s+\p{{Ll}}|,)")


def _remove_expanded_measure_dots(text: str, language: str) -> str:
    """Drop the abbreviation dot of a measured unit in the source, before TN.

    It is decided on the source text; NeMo's answer is never rewritten.
    """
    pattern = _measure_dot_pattern(language)
    if pattern is None:
        return text
    return pattern.sub(lambda match: match.group(0)[:-1], text)


# A text is normalised in worker processes when at least this many of its
# cores are still to be answered: NeMo is pure Python on one core, about a
# quarter of a second per core of a book, and a worker costs a second or two
# to start and load the grammars. Each worker holds its own grammars, about
# 300 MB, so there are at most four. One worker is no faster than the job
# doing the work itself, so there are never fewer than two.
_PARALLEL_MIN_CORES = 64
_MAX_WORKERS = 4
_CORES_PER_TASK = 8


class _NormalizerUnavailable(RuntimeError):
    """NeMo could not be loaded for a unit the cache did not hold."""


class _WorkerFailure(RuntimeError):
    """NeMo raised for a core in a worker process; the message says what."""


def normalize_nemo_language(language: str) -> str | None:
    """Return NeMo's language code when deterministic TN supports the selection."""
    normalized = str(language or "").strip().lower().replace("_", "-")
    if not normalized:
        return None

    normalized = NEMO_LANGUAGE_ALIASES.get(normalized, normalized)
    if normalized in NEMO_TEXT_NORMALIZATION_LANGUAGES:
        return normalized

    if "-" in normalized:
        base_language = normalized.split("-", 1)[0]
        if base_language in NEMO_TEXT_NORMALIZATION_LANGUAGES:
            return base_language

    return None


def _get_cache_dir(language: str) -> str:
    """The folder with one language's grammars.

    NeMo gives some of them another language's file names: Hindi's verbalizer
    is called English, Japanese's tagger Chinese. In a shared folder one
    language would read by the other's rules.
    """
    configured = str(os.environ.get("PANDRATOR_NEMO_CACHE_DIR") or "").strip()
    if configured:
        cache_dir = os.path.abspath(os.path.expanduser(configured))
    else:
        cache_root = str(os.environ.get("XDG_CACHE_HOME") or "").strip()
        if not cache_root:
            cache_root = os.path.join(os.path.expanduser("~"), ".cache")
        cache_dir = os.path.join(cache_root, "nemo_text_processing")
    cache_dir = os.path.join(cache_dir, language)

    os.makedirs(cache_dir, exist_ok=True)
    return cache_dir


def _create_normalizer(language: str):
    from nemo_text_processing.text_normalization.normalize import Normalizer

    return Normalizer(
        input_case=_NORMALIZER_OPTIONS["input_case"],
        lang=language,
        deterministic=_NORMALIZER_OPTIONS["deterministic"],
        cache_dir=_get_cache_dir(language),
        overwrite_cache=False,
        post_process=_NORMALIZER_OPTIONS["post_process"],
    )


def _grammars_built(language: str) -> bool:
    """Whether the cache folder already holds this language's grammars."""
    return any(
        name.endswith(".far") and not name.endswith(("_verbalizer.far", "_post_processing.far"))
        for name in os.listdir(_get_cache_dir(language))
    )


def _write_grammars(language: str, directory: str) -> None:
    """The child process's work: build a language's grammars into a folder."""
    _exit_with_parent()
    os.environ["PANDRATOR_NEMO_CACHE_DIR"] = directory
    _create_normalizer(language)


def _build_grammars_in_child(language: str) -> None:
    """Build grammars in another process, so this one keeps running.

    NeMo's compilation holds the interpreter lock for most of its half minute,
    which stalls every other thread, database writes included. The files appear
    in the cache folder only when the child has finished them all. If the child
    fails, the caller builds them itself.
    """
    try:
        cache_dir = _get_cache_dir(language)
        with tempfile.TemporaryDirectory(prefix=".building-", dir=cache_dir) as staging:
            child = multiprocessing.get_context("spawn").Process(
                target=_write_grammars, args=(language, staging)
            )
            child.start()
            try:
                while child.exitcode is None:
                    child.join(0.5)
                    raise_if_stopped()
            except PreparationStopped:
                child.terminate()
                child.join()
                raise
            if child.exitcode != 0:
                logging.warning(
                    "Building the '%s' reading rules in another process failed "
                    "(exit code %s); building them here.",
                    language,
                    child.exitcode,
                )
                return
            built = os.path.join(staging, language)
            for name in os.listdir(built):
                os.replace(os.path.join(built, name), os.path.join(cache_dir, name))
    except PreparationStopped:
        raise
    except Exception as exc:
        logging.warning(
            "Could not build the '%s' reading rules in another process (%s); building them here.",
            language,
            exc,
        )


def _get_normalizer(language: str, report: Callable[[str], None] | None = None):
    """The loaded normaliser for a language, or ``None`` when NeMo cannot load.

    ``report`` is told when the grammars have to be built first, and again
    when that is over.
    """
    with _NORMALIZER_LOCK:
        if language in _NORMALIZER_CACHE:
            return _NORMALIZER_CACHE[language]
        failed_at = _FAILED_AT.get(language)
        if failed_at is not None and time.monotonic() - failed_at < _RETRY_AFTER_S:
            return None

        try:
            first_build = not _grammars_built(language)
            if first_build:
                if report is not None:
                    report(
                        f"Preparing the reading rules for {_LANGUAGE_NAMES[language]}. "
                        "This happens once and takes up to a minute."
                    )
                _build_grammars_in_child(language)
            normalizer = _create_normalizer(language)
            if first_build and report is not None:
                report("Normalizing narration text")
        except PreparationStopped:
            raise
        except Exception as exc:
            _FAILED_AT[language] = time.monotonic()
            logging.warning(
                "NeMo text normalization is unavailable for language '%s' "
                "(tried again after a minute): %s",
                language,
                exc,
            )
            return None

        _FAILED_AT.pop(language, None)
        _NORMALIZER_CACHE[language] = normalizer
        return normalizer


def _split_long_unit(text: str) -> list[str]:
    words = list(_NON_WHITESPACE_RE.finditer(text))
    if len(words) <= _MAX_WORDS_PER_NORMALIZATION_UNIT:
        return [text]

    units = []
    start = 0
    for word_index in range(
        _MAX_WORDS_PER_NORMALIZATION_UNIT, len(words), _MAX_WORDS_PER_NORMALIZATION_UNIT
    ):
        end = words[word_index - 1].end()
        units.append(text[start:end])
        start = end
    units.append(text[start:])
    return units


def _call_normalizer(normalizer, core: str) -> str:
    return str(
        normalizer.normalize(
            core,
            verbose=False,
            punct_pre_process=_NORMALIZER_OPTIONS["punct_pre_process"],
            punct_post_process=_NORMALIZER_OPTIONS["punct_post_process"],
        )
        or ""
    )


def _normalize_body_segment(normalize_core: Callable[[str], str], body: str, language: str) -> str:
    if not body or not body.strip():
        return body

    leading = body[: len(body) - len(body.lstrip())]
    trailing = body[len(body.rstrip()) :]
    body_end = len(body) - len(trailing) if trailing else len(body)
    core = body[len(leading) : body_end]
    if not core:
        return body

    try:
        # The source is returned as it was whenever NeMo gives no answer.
        normalized = normalize_core(_remove_expanded_measure_dots(core, language))
    except PreparationStopped:
        raise
    except _NormalizerUnavailable:
        return body
    except Exception as exc:
        logging.warning("NeMo text normalization skipped a text segment: %s", exc)
        return body

    if not str(normalized or "").strip():
        logging.warning(
            "NeMo text normalization returned an empty text segment; using the source text."
        )
        return body
    if _INTERNAL_TOKEN_MARKUP_RE.search(str(normalized)):
        logging.warning(
            "NeMo text normalization returned internal token markup; using the source text."
        )
        return body
    return f"{leading}{normalized}{trailing}"


def _normalize_body_with_literal_apostrophes(
    normalize_core: Callable[[str], str], body: str, language: str
) -> str:
    matches = [
        match
        for match in _LEADING_APOSTROPHE_WORD_RE.finditer(body)
        if match.group(2) and match.group(2)[0].islower()
    ]
    if not matches:
        return _normalize_body_segment(normalize_core, body, language)

    normalized_parts = []
    cursor = 0
    for match in matches:
        normalized_parts.append(
            _normalize_body_segment(normalize_core, body[cursor : match.start()], language)
        )
        normalized_parts.append(match.group(0))
        cursor = match.end()
    normalized_parts.append(_normalize_body_segment(normalize_core, body[cursor:], language))
    return "".join(normalized_parts)


def _normalize_unit(normalize_core: Callable[[str], str], text: str, language: str) -> str:
    if not text or not text.strip():
        return text

    leading = text[: len(text) - len(text.lstrip())]
    trailing = text[len(text.rstrip()) :]
    body_end = len(text) - len(trailing) if trailing else len(text)
    body = text[len(leading) : body_end]
    if not body:
        return text

    normalized = _normalize_body_with_literal_apostrophes(normalize_core, body, language)
    return f"{leading}{normalized}{trailing}"


def _cores_of(pieces: list[str], language: str) -> list[str]:
    """Every core the normalising pass over ``pieces`` will ask NeMo for, in order.

    The same functions as the real pass walk the text, with a stand-in that
    records each core and answers a placeholder, so the two cannot disagree.
    """
    cores: list[str] = []

    def record(core: str) -> str:
        cores.append(core)
        return "-"

    for piece in pieces:
        if piece.startswith(_CHAPTER_MARKER) or piece.lstrip("\r\n") == "":
            continue
        for unit in _split_long_unit(piece):
            _normalize_unit(record, unit, language)
    return cores


def _worker_count(missing: int) -> int:
    if missing < _PARALLEL_MIN_CORES:
        return 0
    available = (os.cpu_count() or 1) - 1
    workers = max(0, min(available, _MAX_WORKERS, missing // _CORES_PER_TASK))
    return workers if workers >= 2 else 0


_WORKER_NORMALIZER = None


def _exit_with_parent() -> None:
    """End this worker process when the process that started it ends.

    A pool's workers wait for work until the pool tells them to stop. If
    the job's process is killed, nothing tells them, and each would keep
    NeMo's grammars in memory for good. The parent's sentinel is ready once
    the parent has gone, on every platform.
    """
    parent = multiprocessing.parent_process()
    if parent is None:
        return

    def watch() -> None:
        parent.join()
        os._exit(0)

    threading.Thread(target=watch, name="nemo-worker-parent-watch", daemon=True).start()


def _worker_start(language: str) -> None:
    global _WORKER_NORMALIZER
    _exit_with_parent()
    _WORKER_NORMALIZER = _create_normalizer(language)


def _worker_normalize(cores: list[str]) -> list[tuple[bool, str]]:
    answers: list[tuple[bool, str]] = []
    for core in cores:
        try:
            answers.append((True, _call_normalizer(_WORKER_NORMALIZER, core)))
        except Exception as exc:
            answers.append((False, f"{type(exc).__name__}: {exc}"))
    return answers


def _answers_in_workers(
    language: str, cores: list[str], workers: int
) -> dict[str, tuple[bool, str]]:
    """NeMo's answer for each core, from ``workers`` spawned processes.

    Spawned, not forked: the caller is a worker with threads and open
    database connections. Each process loads the grammars from the cache
    the caller's normaliser has already written. If the processes cannot
    be started or one dies, what they answered is kept and the caller
    answers the rest itself.
    """
    # The longest first, so no worker is left with a long tail.
    ordered = sorted(cores, key=len, reverse=True)
    tasks = [
        ordered[start : start + _CORES_PER_TASK]
        for start in range(0, len(ordered), _CORES_PER_TASK)
    ]
    answers: dict[str, tuple[bool, str]] = {}
    try:
        pool = concurrent.futures.ProcessPoolExecutor(
            max_workers=workers,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=_worker_start,
            initargs=(language,),
        )
        finished = False
        try:
            futures = {pool.submit(_worker_normalize, task): task for task in tasks}
            waiting = set(futures)
            while waiting:
                done, waiting = concurrent.futures.wait(
                    waiting, timeout=0.5, return_when=concurrent.futures.FIRST_COMPLETED
                )
                for future in done:
                    answers.update(zip(futures[future], future.result(), strict=True))
                raise_if_stopped()
            finished = True
        finally:
            # A cancelled preparation does not wait for passages under way.
            pool.shutdown(wait=finished, cancel_futures=True)
    except PreparationStopped:
        raise
    except Exception as exc:
        logging.warning(
            "NeMo text normalization could not use worker processes (%s); "
            "normalizing the remaining %d segments here.",
            exc,
            len(cores) - len(answers),
        )
    return answers


def _cache_identity(language: str) -> dict[str, object] | None:
    """What besides the text decides NeMo's answer; None when NeMo is absent."""
    try:
        versions = {
            "nemo_text_processing": metadata.version("nemo_text_processing"),
            "pynini": metadata.version("pynini"),
        }
    except metadata.PackageNotFoundError:
        return None
    return {"language": language, "options": _NORMALIZER_OPTIONS, **versions}


def _core_normalizer(
    language: str,
    answered: dict[str, tuple[bool, str]],
    normalizer=None,
    report: Callable[[str], None] | None = None,
) -> Callable[[str], str]:
    """NeMo's answer for a core: a worker's, or computed here.

    ``normalizer`` is the one already loaded, if any; otherwise it is loaded
    on the first core that needs it. What that load answered is kept for the
    rest of this text, ``None`` included, so a text is never part normalised
    and part not.
    """
    looked_up = normalizer is not None
    loaded = normalizer

    def compute(core: str) -> str:
        nonlocal looked_up, loaded
        found = answered.get(core)
        if found is not None:
            ok, value = found
            if ok:
                return value
            raise _WorkerFailure(value)
        if not looked_up:
            looked_up = True
            loaded = _get_normalizer(language, report)
        if loaded is None:
            raise _NormalizerUnavailable(language)
        return _call_normalizer(loaded, core)

    return compute


def normalize_text_for_tts(
    text: str, language: str, report: Callable[[str], None] | None = None
) -> str:
    """Convert written text to spoken form while preserving Pandrator structure.

    The cores the cache does not hold are normalised in worker processes
    when there are many of them; the pass that builds the text is the same
    either way, and so is its answer. ``report`` hears about a first build
    of the language's grammars.
    """
    nemo_language = normalize_nemo_language(language)
    if not text or nemo_language is None:
        return text

    cache = text_pipeline_cache.active()
    identity = _cache_identity(nemo_language) if cache is not None else None
    digest = (
        text_pipeline_cache.identity_digest("nemo", identity)
        if cache is not None and identity is not None
        else None
    )

    output = []
    with _NORMALIZER_LOCK:
        pieces = [piece for piece in _PROTECTED_BOUNDARY_RE.split(text) if piece]
        missing = list(dict.fromkeys(_cores_of(pieces, nemo_language)))
        normalizer = None
        if cache is not None and digest is not None:
            missing = [core for core in missing if not cache.holds(digest, core)]
        else:
            normalizer = _get_normalizer(nemo_language, report)
            if normalizer is None:
                return text
        answered: dict[str, tuple[bool, str]] = {}
        workers = _worker_count(len(missing))
        if workers:
            # The grammars are loaded (and on the first run compiled into the
            # cache folder) here first, so the workers only read them.
            if normalizer is None:
                normalizer = _get_normalizer(nemo_language, report)
            if normalizer is not None:
                answered = _answers_in_workers(nemo_language, missing, workers)
        compute = _core_normalizer(nemo_language, answered, normalizer, report)
        normalize_core = compute
        if cache is not None and digest is not None:
            kept, kept_digest = cache, digest

            def cached(core: str) -> str:
                return kept.answer("nemo", kept_digest, core, compute)

            normalize_core = cached

        for protected_piece in pieces:
            raise_if_stopped()
            if protected_piece.startswith(_CHAPTER_MARKER) or protected_piece.lstrip("\r\n") == "":
                output.append(protected_piece)
                continue
            output.extend(
                _normalize_unit(normalize_core, unit, nemo_language)
                for unit in _split_long_unit(protected_piece)
            )

    return "".join(output)
