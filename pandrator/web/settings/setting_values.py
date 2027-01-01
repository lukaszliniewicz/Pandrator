"""Whether a setting that somebody saves can have an effect at all.

One check for the settings of a project and for the defaults, from what
``parameter_definitions`` says about each setting. What is stored already is
left alone, so that a project from an earlier version can still be changed.
"""

from __future__ import annotations

from collections.abc import Mapping
from difflib import get_close_matches
from typing import Any

from .parameter_definitions import PARAMETER_DEFINITIONS
from .settings_policy import RUNTIME_SETTING_ALIASES, normalize_subtitle_selection

#: Sections with a stricter check of their own.
_CHECKED_ELSEWHERE = frozenset({"stt", "source_passages"})
#: Names that work without a description.
_UNDESCRIBED = frozenset(
    {
        "audio_cpp_model_settings",
        "glossary_id",
        "mix_audio_bitrate",
        "tts_service",
        "web_research_source_chars",
    }
)
#: Kept as text, and understood as a list or an object too (``normalize_glossary``).
_TEXT_OR_ENTRIES = frozenset({"glossary"})
_TYPES: dict[str, tuple[type | tuple[type, ...], str]] = {
    "boolean": (bool, "true or false"),
    "integer": ((int, float), "a number"),
    "number": ((int, float), "a number"),
    "string": (str, "text"),
    "object": (Mapping, "an object"),
    "array": (list, "a list"),
}


def check_setting_values(section: str, value: object, stored: object = None) -> None:
    """Refuse a value of the wrong kind, out of range, or that is no choice."""
    if section in _CHECKED_ELSEWHERE or section not in PARAMETER_DEFINITIONS:
        return
    if not isinstance(value, Mapping):
        raise ValueError(f"The {section} settings must be an object.")
    before = stored if isinstance(stored, Mapping) else {}
    for name, item in value.items():
        definition = PARAMETER_DEFINITIONS[section].get(name)
        if definition is None or item is None or item == "" or before.get(name) == item:
            continue
        _check(section, name, item, definition)


def unlisted_settings(section: str, value: object) -> list[dict[str, str | None]]:
    """The names that nobody has described, each with the one that may have been meant.

    They are stored: some are for a speech service, and some work without being described.
    """
    if section in _CHECKED_ELSEWHERE or section not in PARAMETER_DEFINITIONS:
        return []
    names = {
        *PARAMETER_DEFINITIONS[section],
        *RUNTIME_SETTING_ALIASES.get(section, {}).values(),
        *_UNDESCRIBED,
    }
    unlisted = sorted(set(value) - names) if isinstance(value, Mapping) else []
    return [
        {
            "name": name,
            "did_you_mean": next(iter(get_close_matches(name, sorted(names), n=1)), None),
        }
        for name in unlisted
    ]


def _check(section: str, name: str, item: Any, definition: Mapping[str, Any]) -> None:
    place = f"The {section} setting {name}"
    if name in _TEXT_OR_ENTRIES and isinstance(item, (Mapping, list)):
        return
    if name == "subtitle_selection":
        item = normalize_subtitle_selection(item)
    if definition["default"] is not None:
        wanted, in_words = _TYPES[str(definition["value_type"])]
        if not isinstance(item, wanted) or (isinstance(item, bool) and wanted is not bool):
            raise ValueError(f"{place} must be {in_words}.")
    choices = definition.get("choices")
    if choices and item not in choices:
        raise ValueError(f"{place} must be one of {', '.join(map(str, choices))}.")
    if isinstance(item, (int, float)) and not isinstance(item, bool):
        low, high = definition.get("minimum"), definition.get("maximum")
        if low is not None and item < low:
            raise ValueError(f"{place} must be at least {low}.")
        if high is not None and item > high:
            raise ValueError(f"{place} must be at most {high}.")
