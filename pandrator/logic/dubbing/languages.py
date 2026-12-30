"""Language helpers shared by Pandrator dubbing services."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path

_REGISTRY_PATH = Path(__file__).resolve().parents[1] / "language_registry.json"


@lru_cache(maxsize=1)
def _registry_index() -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """Index the published language registry: tags, names and ISO 639-2 codes."""

    data = json.loads(_REGISTRY_PATH.read_text(encoding="utf-8"))
    labels: dict[str, str] = {}
    aliases: dict[str, str] = {}
    candidates: dict[str, set[str]] = defaultdict(set)
    iso_to_tag: dict[str, str] = {}
    for entry in data.get("languages", []):
        if not isinstance(entry, dict):
            continue
        tag = str(entry.get("tag") or "").strip().casefold()
        label = str(entry.get("label") or "").strip()
        if not tag or not label:
            continue
        labels.setdefault(tag, label)
        for name in [label, *entry.get("aliases", [])]:
            if not isinstance(name, str):
                continue
            key = name.strip().casefold().replace("_", "-")
            if not key:
                continue
            candidates[key].add(tag)
            if len(tag) == 2 and key.isalpha() and len(key) == 3:
                iso_to_tag.setdefault(key, tag)
    # A few ISO 639-1 languages have no three-letter alias in the registry.
    iso_to_tag.update(
        {
            "aka": "ak",
            "dzo": "dz",
            "kon": "kg",
            "kik": "ki",
            "mlg": "mg",
            "ssw": "ss",
            "sot": "st",
        }
    )
    for key, tags in candidates.items():
        if len(tags) == 1:
            aliases[key] = next(iter(tags))
        elif key in labels:
            aliases[key] = key
        elif any(len(tag) == 2 for tag in tags):
            aliases[key] = next(tag for tag in sorted(tags) if len(tag) == 2)
    return labels, aliases, iso_to_tag


_REGISTRY_LABELS, _REGISTRY_ALIASES, _ISO_TO_TAG = _registry_index()

_EXPLICIT_LANGUAGE_ALIASES = {
    "english": "en",
    "spanish": "es",
    "french": "fr",
    "german": "de",
    "italian": "it",
    "portuguese": "pt",
    "polish": "pl",
    "turkish": "tr",
    "russian": "ru",
    "dutch": "nl",
    "czech": "cs",
    "arabic": "ar",
    "bulgarian": "bg",
    "burmese": "my",
    "chinese": "zh-cn",
    "croatian": "hr",
    "danish": "da",
    "estonian": "et",
    "finnish": "fi",
    "greek": "el",
    "japanese": "ja",
    # The last name for a code becomes its display name.
    "jav": "jv",
    "jw": "jv",
    "javanese": "jv",
    "日本語": "ja",
    "chinese (traditional)": "zh-tw",
    "chinese (simplified)": "zh-cn",
    "traditional chinese": "zh-tw",
    "simplified chinese": "zh-cn",
    "한국어": "ko",
    "hungarian": "hu",
    "korean": "ko",
    "hindi": "hi",
    "latvian": "lv",
    "lithuanian": "lt",
    "maltese": "mt",
    "romanian": "ro",
    "serbian": "sr",
    "slovak": "sk",
    "slovenian": "sl",
    "swedish": "sv",
    "ukrainian": "uk",
    "welsh": "cy",
}

LANGUAGE_CODE_ALIASES = {**_EXPLICIT_LANGUAGE_ALIASES}

# Names and ISO 639-2/3 aliases from the language registry, without replacing
# the explicit aliases above.
for _name, _tag in _REGISTRY_ALIASES.items():
    if "-" not in _name:
        LANGUAGE_CODE_ALIASES.setdefault(_name, _tag)

FFMPEG_SUBTITLE_LANGUAGE_CODES = {
    "en": "eng",
    "es": "spa",
    "fr": "fra",
    "de": "deu",
    "it": "ita",
    "pt": "por",
    "pl": "pol",
    "tr": "tur",
    "ru": "rus",
    "nl": "nld",
    "cs": "ces",
    "ar": "ara",
    "bg": "bul",
    "zh": "zho",
    "zh-cn": "zho",
    "zh-tw": "zho",
    "hr": "hrv",
    "da": "dan",
    "et": "est",
    "fi": "fin",
    "el": "ell",
    "ja": "jpn",
    "hu": "hun",
    "ko": "kor",
    "hi": "hin",
    "lv": "lav",
    "lt": "lit",
    "mt": "mlt",
    "ro": "ron",
    "sk": "slk",
    "sl": "slv",
    "sv": "swe",
    "uk": "ukr",
}

# The full ISO 639-2 table of registered two-letter languages.
for _iso, _tag in _ISO_TO_TAG.items():
    FFMPEG_SUBTITLE_LANGUAGE_CODES[_tag] = _iso

LANGUAGE_DISPLAY_NAMES = {code: name.title() for name, code in _EXPLICIT_LANGUAGE_ALIASES.items()}
LANGUAGE_DISPLAY_NAMES.update(
    {tag: label for tag, label in _REGISTRY_LABELS.items() if len(tag) == 2}
)
LANGUAGE_DISPLAY_NAMES.update(
    {
        "ja": "Japanese",
        "ko": "Korean",
        "zh": "Chinese",
        "zh-cn": "Chinese (Simplified)",
        "zh-tw": "Chinese (Traditional)",
    }
)

# Three-letter codes such as "eng" or "fra" name the same languages.
_ISO_639_2_TO_CODE = {
    iso: code for code, iso in reversed(FFMPEG_SUBTITLE_LANGUAGE_CODES.items()) if "-" not in code
}
# The older of the two three-letter codes, which Matroska files carry.
_ISO_639_2_TO_CODE.update(
    {
        "alb": "sq",
        "arm": "hy",
        "baq": "eu",
        "bur": "my",
        "chi": "zh",
        "cze": "cs",
        "dut": "nl",
        "fre": "fr",
        "geo": "ka",
        "ger": "de",
        "gre": "el",
        "ice": "is",
        "mac": "mk",
        "mao": "mi",
        "may": "ms",
        "per": "fa",
        "rum": "ro",
        "slo": "sk",
        "tib": "bo",
        "wel": "cy",
    }
)


def _registry_tag(language: str) -> str:
    """Resolve a language name or tag to its canonical registry tag."""

    text = str(language or "").strip().casefold().replace("_", "-")
    if not text or text in {"auto", "und", "unknown"}:
        return ""
    if text in _REGISTRY_LABELS:
        return text
    if text in _REGISTRY_ALIASES:
        return _REGISTRY_ALIASES[text]
    base = text.split("-")[0]
    if base in _REGISTRY_LABELS:
        return base
    return _REGISTRY_ALIASES.get(base, "")


def normalize_language_code(language: str, default: str = "und") -> str:
    """Normalize user-facing language names and service codes."""
    normalized = str(language or "").strip().lower().replace("_", "-")
    if not normalized:
        return default
    if normalized in LANGUAGE_CODE_ALIASES:
        return LANGUAGE_CODE_ALIASES[normalized]
    iso_aliases = {"jpn": "ja", "kor": "ko", "zho": "zh", "chi": "zh", "cmn": "zh"}
    normalized = iso_aliases.get(normalized, normalized)
    parts = normalized.split("-")
    base = iso_aliases.get(parts[0], parts[0])
    if base in {"ja", "ko"}:
        return base
    if base == "zh":
        if "hant" in parts or any(part in {"tw", "hk", "mo"} for part in parts):
            return "zh-tw"
        if "hans" in parts or any(part in {"cn", "sg"} for part in parts):
            return "zh-cn"
        return "zh"
    if normalized in FFMPEG_SUBTITLE_LANGUAGE_CODES:
        return normalized
    if normalized in _ISO_639_2_TO_CODE:
        return _ISO_639_2_TO_CODE[normalized]
    if base in FFMPEG_SUBTITLE_LANGUAGE_CODES and len(parts) > 1:
        return normalized if len(normalized) <= 5 else base
    return normalized if len(normalized) <= 5 else default


def _subtitle_language(language: str) -> tuple[str, str]:
    """Resolve a language to its canonical registry tag and English name."""

    text = str(language or "").strip().casefold().replace("_", "-")
    if not text or text in {"auto", "und", "unknown"}:
        return "", ""
    normalized = normalize_language_code(text, default="")
    if text in _REGISTRY_LABELS:
        if text in {"zh-hans", "zh-hant"} and normalized in LANGUAGE_DISPLAY_NAMES:
            return normalized, LANGUAGE_DISPLAY_NAMES[normalized]
        return text, _REGISTRY_LABELS[text]
    for candidate in (normalized, text):
        if not candidate:
            continue
        tag = _registry_tag(candidate)
        if tag:
            if candidate in LANGUAGE_DISPLAY_NAMES:
                return candidate, LANGUAGE_DISPLAY_NAMES[candidate]
            return tag, _REGISTRY_LABELS.get(tag, "")
    return normalized, ""


def ffmpeg_subtitle_language_code(language: str, default: str = "und") -> str:
    """Return an ISO 639-2 three-letter code suitable for FFmpeg metadata."""

    tag, _title = _subtitle_language(language)
    normalized = normalize_language_code(language, default="")
    base = (tag or normalized).split("-")[0].strip().lower()
    code = FFMPEG_SUBTITLE_LANGUAGE_CODES.get(base)
    if code:
        return code
    if len(base) == 3 and base.isalpha():
        return base
    return default


def subtitle_language_title(language: str, default: str = "") -> str:
    """Return the language's English name from the registry for a track title."""

    _tag, title = _subtitle_language(language)
    return title or default


_UNKNOWN_LANGUAGE_VALUES = frozenset({"", "auto", "und", "unknown"})


class TranslationLanguageConflict(ValueError):
    """A translation asks for the same language it reads."""

    code = "validation_error"


def _normalised_language_tag(value: object) -> str:
    text = str(value or "").strip().lower().replace("_", "-")
    if text in _UNKNOWN_LANGUAGE_VALUES:
        return ""
    if text in LANGUAGE_CODE_ALIASES:
        return LANGUAGE_CODE_ALIASES[text]
    parts = [part for part in text.split("-") if part]
    if not parts:
        return ""
    base = parts[0]
    if base in LANGUAGE_CODE_ALIASES:
        base = LANGUAGE_CODE_ALIASES[base]
    else:
        mapped = normalize_language_code(base, default="")
        if mapped:
            base = mapped
    if not base or base in _UNKNOWN_LANGUAGE_VALUES:
        return ""
    return "-".join([base, *parts[1:]])


def _subtags(rest: str) -> set[str]:
    """Script, region and variants, with an extension such as ``x-us`` as one."""
    parts = [part for part in rest.split("-") if part]
    for index, part in enumerate(parts):
        if len(part) == 1:
            return {*parts[:index], "-".join(parts[index:])}
    return set(parts)


def translation_language_conflict(source_language: object, target_language: object) -> str | None:
    """Return the refusal sentence when both sides name the same language.

    Equal tags are refused. A target without a region or script is refused
    when its base language matches the source, while a target that names a
    region or script the source does not have is allowed. An unknown source
    language never refuses.
    """

    source = _normalised_language_tag(source_language)
    target = _normalised_language_tag(target_language)
    if not source or not target:
        return None
    if source == target:
        return _translation_language_message(source, target)
    source_base, _, source_rest = source.partition("-")
    target_base, _, target_rest = target.partition("-")
    if source_base != target_base:
        return None
    if _subtags(target_rest) - _subtags(source_rest):
        return None
    return _translation_language_message(source, target)


def _translation_language_message(source: str, target: str) -> str:
    return (
        f"The target language '{target}' is the same language as the source '{source}'. "
        "Choose a different target language, or a regional or script variant such as "
        "pt-BR or zh-Hant. "
        "If the source is in another language, correct its language first."
    )


def require_distinct_translation_languages(
    source_language: object, target_language: object
) -> None:
    message = translation_language_conflict(source_language, target_language)
    if message is not None:
        raise TranslationLanguageConflict(message)


def translation_source_language_from_settings(
    settings: Mapping[str, object], fallback: object = ""
) -> str:
    """The source language the translation settings name, without assuming one."""

    values = [
        str(settings.get(key) or "").strip()
        for key in ("original_language", "stt_language", "whisper_language")
        if str(settings.get(key) or "").strip()
    ]
    if not values and str(settings.get("source_language") or "").strip():
        values = [str(settings.get("source_language")).strip()]
    for value in values:
        if value.lower() not in _UNKNOWN_LANGUAGE_VALUES - {""}:
            return value
    if values:
        return values[0]
    return str(fallback or "")
