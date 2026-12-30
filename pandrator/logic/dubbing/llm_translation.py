"""LLM-backed subtitle translation using Pandrator provider settings."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import Any

from .. import llm_handler
from .correction_splits import validate_turn_merge
from .languages import LANGUAGE_DISPLAY_NAMES, normalize_language_code
from .llm_config import resolve_dubbing_llm_settings
from .llm_correction import DEFAULT_LLM_CHAR_LIMIT, extract_json_payload
from .models import SubtitleSegment
from .pause_policy import logical_pause_instructions, validate_logical_merge_pauses
from .srt_utils import (
    compose_srt,
    create_translation_blocks,
    normalize_timing_context_mode,
    parse_srt,
    split_speaker_label,
    subtitle_boundary_cue,
    subtitle_task_cue,
    timing_context_mode_from_settings,
)

logger = logging.getLogger(__name__)

DEEPL_MAX_REQUEST_BYTES = 120 * 1024
DEEPL_MAX_ITEMS_PER_REQUEST = 50
DEFAULT_TRANSLATION_STRUCTURED_ATTEMPTS = 3
DEFAULT_TRANSLATION_RECOVERY_SPLIT_DEPTH = 3
ProgressCallback = Callable[[float, str | None], None]
UnitCompletedCallback = Callable[[str, dict[str, Any]], None]
DEEPL_LANGUAGE_MAP = {
    "english": "EN-US",
    "en": "EN-US",
    "en-us": "EN-US",
    "en-gb": "EN-GB",
    "german": "DE",
    "de": "DE",
    "french": "FR",
    "fr": "FR",
    "spanish": "ES",
    "es": "ES",
    "italian": "IT",
    "it": "IT",
    "dutch": "NL",
    "nl": "NL",
    "polish": "PL",
    "pl": "PL",
    "russian": "RU",
    "ru": "RU",
    "portuguese": "PT-PT",
    "pt": "PT-PT",
    "pt-pt": "PT-PT",
    "pt-br": "PT-BR",
    "chinese": "ZH",
    "zh": "ZH",
    "japanese": "JA",
    "ja": "JA",
    "bulgarian": "BG",
    "bg": "BG",
    "czech": "CS",
    "cs": "CS",
    "danish": "DA",
    "da": "DA",
    "greek": "EL",
    "el": "EL",
    "estonian": "ET",
    "et": "ET",
    "finnish": "FI",
    "fi": "FI",
    "hungarian": "HU",
    "hu": "HU",
    "lithuanian": "LT",
    "lt": "LT",
    "latvian": "LV",
    "lv": "LV",
    "romanian": "RO",
    "ro": "RO",
    "slovak": "SK",
    "sk": "SK",
    "slovenian": "SL",
    "sl": "SL",
    "swedish": "SV",
    "sv": "SV",
}

TRANSLATION_PROMPT_TEMPLATE = """Your task: translate subtitles from {source_lang} to {target_lang}. You will receive {subtitle_count} subtitles.

Instructions:
1. You will receive an array of subtitle cues in JSON format. Each cue has a stable `cue_id` and a `text` field.
2. Translate the "text" of each subtitle.
3. {identity_policy}
4. {response_structure}
5. {removal_policy}
6. Use normal target-language written conventions for numbers, dates, amounts, and Roman numerals; do not spell them out mechanically.
7. It is ok for a subtitle to not end in punctuation if the following subtitle continues the sentence/thought. You don't have to add "..." - in fact, don't do it.
8. {phrasing_policy}
9. {projection_policy}
10. Do not add ANY comments, confirmations, explanations, or questions. {output_only_instruction}
11. Before outputting your answer, validate its formatting. {validation_instruction}
12. Do not add speaker names, speaker numbers, or bracketed speaker labels to translated text. Preserve each supplied `speaker` by default. {known_speakers_policy}
13. {cue_context_policy}
14. {overlap_policy}
"""

CONTEXT_PROMPT_TEMPLATE = """
For additional context, this is the final version of the previous subtitle block processed by you before:
{context_previous_response}
""".strip()

GLOSSARY_INSTRUCTIONS_TRANSLATION = """
Use the following glossary. Apply it flexibly, considering different forms of speech parts, like declination and conjugation. The purpose of it is to make the translation coherent:
{glossary}

After your translation, if you identify important terms for consistent translation, add them below the [GLOSSARY] tag as 'word or phrase in source language = translated word or phrase in target language'. Include only NEW entries, not ones already in the glossary.
""".strip()

STRUCTURED_GLOSSARY_INSTRUCTIONS_TRANSLATION = """
Use the existing mappings supplied once in `task.glossary`, applying them flexibly across inflection and conjugation. If you identify important NEW terminology for later batches, return only those additions in `glossary_updates`; do not repeat existing mappings.
""".strip()


@dataclass(frozen=True)
class TranslationResult:
    srt_content: str
    block_responses: list[dict[str, Any]]
    glossary: dict[str, str]
    cost: float = 0.0
    response_count: int = 0
    output_path: str = ""
    cost_sources: tuple[str, ...] = ()
    usage: dict[str, Any] = field(default_factory=dict)
    speaker_by_subtitle: dict[int, str] = field(default_factory=dict)
    logical_passages: list[dict[str, Any]] | None = None


def _report_progress(
    callback: ProgressCallback | None,
    value: float,
    detail: str,
) -> None:
    if callback is None:
        return
    callback(max(0.0, min(1.0, float(value))), detail)


def get_deepl_language_code(language: str) -> str:
    normalized = str(language or "").strip()
    if not normalized:
        return ""
    code = normalize_language_code(normalized, default="")
    if code in {"ja", "ko", "zh-cn", "zh-tw"}:
        return {"ja": "JA", "ko": "KO", "zh-cn": "ZH-HANS", "zh-tw": "ZH-HANT"}[code]
    # A name ("Turkish") becomes its code; DeepL refuses anything else.
    return DEEPL_LANGUAGE_MAP.get(
        normalized.lower(),
        normalized.upper() if len(normalized) <= 5 else code.upper() or normalized,
    )


def _build_deepl_translator(auth_key: str) -> Any:
    if not str(auth_key or "").strip():
        raise ValueError("DeepL translation requires DEEPL_API_KEY.")

    try:
        import deepl
    except ImportError as error:  # pragma: no cover - depends on runtime environment
        raise RuntimeError(
            "DeepL translation requires the 'deepl' package to be installed."
        ) from error

    return deepl.DeepLClient(auth_key)


def _deepl_source_language_code(language: str) -> str:
    """Return the DeepL source language when it is known, else auto-detect."""

    normalized = str(language or "").strip().lower()
    if not normalized or normalized == "auto":
        return ""
    code = get_deepl_language_code(language)
    base = code.split("-", 1)[0]
    if base in {"EN", "PT", "ZH"}:
        return base
    return code if base.isalpha() and len(base) in {2, 3} else ""


def _deepl_request_body_bytes(
    texts: list[str], target_code: str, source_code: str = ""
) -> int:
    """Size of the JSON body as the DeepL client sends it through requests."""

    payload: dict[str, Any] = {"text": texts, "target_lang": target_code}
    if source_code:
        payload["source_lang"] = source_code
    return len(json.dumps(payload).encode("utf-8"))


def _split_deepl_request_batches(
    translation_blocks: list[list[dict[str, Any]]],
    target_code: str,
    source_code: str = "",
    *,
    max_bytes: int = DEEPL_MAX_REQUEST_BYTES,
    max_items: int = DEEPL_MAX_ITEMS_PER_REQUEST,
) -> list[list[dict[str, Any]]]:
    """Group whole cues into batches bounded by the encoded request size."""

    batches: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for block in translation_blocks:
        for subtitle in block:
            candidate = [*current, subtitle]
            candidate_texts = [str(item.get("text") or "") for item in candidate]
            if current and (
                len(candidate) > max_items
                or _deepl_request_body_bytes(candidate_texts, target_code, source_code)
                > max_bytes
            ):
                batches.append(current)
                current = [subtitle]
                if _deepl_request_body_bytes(candidate_texts[-1:], target_code, source_code) > max_bytes:
                    raise ValueError("A single subtitle is too large for a DeepL request.")
            else:
                current = candidate
    if current:
        batches.append(current)
    return batches


def _deepl_unit_key(indices: list[int]) -> str:
    digest = hashlib.sha256(
        json.dumps(indices, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:12]
    return f"deepl:{indices[0]}-{indices[-1]}:{digest}"


def _restore_deepl_unit(
    key: str,
    indices: list[int],
    completed_units: Mapping[str, Mapping[str, Any]] | None,
) -> list[str] | None:
    if not completed_units:
        return None
    raw = completed_units.get(key)
    if raw is None or not isinstance(raw, Mapping):
        return None
    if [int(value) for value in raw.get("original_indices", [])] != indices:
        return None
    translations = raw.get("translation")
    if not isinstance(translations, list) or len(translations) != len(indices):
        return None
    return [str(value or "").strip() for value in translations]


def translate_blocks_deepl(
    translation_blocks: list[list[dict[str, Any]]],
    source_language: str,
    target_language: str,
    auth_key: str,
    *,
    translator_factory: Callable[[str], Any] | None = None,
    cancel_event: Any | None = None,
    progress_callback: ProgressCallback | None = None,
    logical_passages: bool = False,
    completed_units: Mapping[str, Mapping[str, Any]] | None = None,
    on_unit_completed: UnitCompletedCallback | None = None,
) -> list[dict[str, Any]]:
    translator = (
        translator_factory(auth_key)
        if translator_factory is not None
        else _build_deepl_translator(auth_key)
    )
    target_code = get_deepl_language_code(target_language)
    source_code = _deepl_source_language_code(source_language)
    batches = _split_deepl_request_batches(
        translation_blocks, target_code, source_code
    )

    translations_by_index: dict[int, str] = {}
    request_count = len(batches)
    if request_count == 0:
        _report_progress(progress_callback, 1.0, "No subtitles require translation")
    for request_index, batch in enumerate(batches, start=1):
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("DeepL translation was canceled.")
        indices = [int(subtitle["index"]) for subtitle in batch]
        key = _deepl_unit_key(indices)
        restored = _restore_deepl_unit(key, indices, completed_units)
        if restored is None:
            texts = [str(subtitle.get("text") or "") for subtitle in batch]
            _report_progress(
                progress_callback,
                (request_index - 1) / request_count,
                f"Sending DeepL request {request_index} of {request_count}",
            )
            kwargs: dict[str, Any] = {"target_lang": target_code}
            if source_code:
                kwargs["source_lang"] = source_code
            # DeepL refuses a list with an empty text. An empty caption stays one.
            written = [text for text in texts if text.strip()]
            result = translator.translate_text(written, **kwargs) if written else []
            results = result if isinstance(result, list) else [result]
            if len(results) != len(written):
                raise ValueError(
                    "DeepL response count mismatch: "
                    f"expected {len(written)}, got {len(results)}."
                )
            answers = iter(results)
            batch_translations = [
                str(getattr(item, "text", item) or "").strip()
                for item in (next(answers) if text.strip() else "" for text in texts)
            ]
            if on_unit_completed is not None:
                on_unit_completed(
                    key,
                    {
                        "version": 1,
                        "kind": "translation",
                        "stage": "translation",
                        "original_indices": indices,
                        "translation": batch_translations,
                        "cost": 0.0,
                        "response_count": 0,
                    },
                )
        else:
            batch_translations = restored
        for index, translated in zip(indices, batch_translations, strict=True):
            translations_by_index[index] = translated
        _report_progress(
            progress_callback,
            request_index / request_count,
            f"Completed DeepL request {request_index} of {request_count}",
        )

    translated_responses: list[dict[str, Any]] = []
    for block in translation_blocks:
        indices = [int(subtitle["index"]) for subtitle in block]
        response: dict[str, Any] = {
            "translation": [translations_by_index[index] for index in indices],
            "new_glossary": "",
            "original_indices": indices,
        }
        if logical_passages:
            response["source_groups"] = [[index] for index in indices]
            response["_logical_passages_version"] = 1
        translated_responses.append(response)

    return translated_responses


def normalize_glossary(value: object) -> dict[str, str]:
    """Normalize saved, manual, or research glossary values into one mapping."""
    if value is None:
        return {}
    if isinstance(value, Mapping):
        return {
            str(source).strip(): str(target).strip()
            for source, target in value.items()
            if str(source).strip() and str(target).strip()
        }
    if isinstance(value, (list, tuple)):
        normalized: dict[str, str] = {}
        for item in value:
            if not isinstance(item, Mapping):
                continue
            source = str(item.get("source") or item.get("term") or "").strip()
            target = str(
                item.get("target") or item.get("translation") or item.get("value") or ""
            ).strip()
            if source and target:
                normalized[source] = target
        return normalized
    text = str(value or "").strip()
    if not text:
        return {}
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return parse_glossary_entries(text)
    return normalize_glossary(payload)


def merge_glossaries(*values: object) -> dict[str, str]:
    """Merge glossary sources deterministically; later sources win case-insensitively."""
    merged: dict[str, str] = {}
    key_by_casefold: dict[str, str] = {}
    for value in values:
        for source, target in normalize_glossary(value).items():
            folded = source.casefold()
            previous_key = key_by_casefold.get(folded)
            if previous_key is not None and previous_key != source:
                merged.pop(previous_key, None)
            key_by_casefold[folded] = source
            merged[source] = target
    return merged


def _write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


def parse_glossary_entries(glossary_text: str) -> dict[str, str]:
    entries: dict[str, str] = {}
    for line in str(glossary_text or "").splitlines():
        if "=" not in line:
            continue
        source, translated = line.split("=", 1)
        source = source.strip()
        translated = translated.strip()
        if source and translated:
            entries[source] = translated
    return entries


def parse_translation_response_details(
    response_text: str,
    expected_count: int | None = None,
    *,
    expected_numbers: list[int] | None = None,
    known_speakers: set[str] | None = None,
    no_remove_subtitles: bool = False,
) -> tuple[list[str], dict[str, str], list[str | None]]:
    """Parse translated text plus optional, validated speaker corrections."""
    translation_text, _separator, glossary_text = str(response_text or "").partition(
        "[GLOSSARY]"
    )
    payload = extract_json_payload(translation_text)
    response_glossary = parse_glossary_entries(glossary_text)
    if isinstance(payload, dict):
        items = payload.get("translations")
        response_glossary = merge_glossaries(
            response_glossary,
            payload.get("glossary_updates"),
            payload.get("glossary"),
        )
    elif isinstance(payload, list):
        items = payload
    else:
        raise ValueError("Translation response must be a JSON array or object.")
    if not isinstance(items, list):
        raise ValueError("Translation response must contain an array.")
    return parse_translation_items_details(
        items,
        expected_count,
        expected_numbers=expected_numbers,
        known_speakers=known_speakers,
        glossary=response_glossary,
        no_remove_subtitles=no_remove_subtitles,
    )


def parse_translation_items_details(
    payload: list[Any],
    expected_count: int | None = None,
    *,
    expected_numbers: list[int] | None = None,
    known_speakers: set[str] | None = None,
    glossary: dict[str, str] | None = None,
    no_remove_subtitles: bool = False,
) -> tuple[list[str], dict[str, str], list[str | None]]:
    """Validate an already-structured translation result without text parsing."""

    if expected_numbers is None:
        if expected_count is None:
            raise ValueError("Expected subtitle identifiers are required.")
        expected_numbers = list(range(1, expected_count + 1))
    else:
        expected_numbers = [int(number) for number in expected_numbers]
        if expected_count is not None and len(expected_numbers) != expected_count:
            raise ValueError("Expected subtitle count and identifiers disagree.")
    if len(set(expected_numbers)) != len(expected_numbers):
        raise ValueError("Expected subtitle identifiers must be unique.")

    if len(payload) != len(expected_numbers):
        raise ValueError(
            "Translation response count mismatch: "
            f"expected {len(expected_numbers)}, got {len(payload)}."
        )

    translations_by_number: dict[int, str] = {}
    speakers_by_number: dict[int, str | None] = {}
    known_by_casefold = {
        speaker.casefold(): speaker for speaker in (known_speakers or set())
    }
    for item in payload:
        if (
            not isinstance(item, dict)
            or not ({"cue_id", "number"} & set(item))
            or "text" not in item
        ):
            raise ValueError(
                "Translation response items must contain 'cue_id' and 'text'."
            )
        raw_number = item.get("cue_id", item.get("number"))
        if isinstance(raw_number, bool):
            raise ValueError("Translation response identifiers must be integers.")
        if isinstance(raw_number, int):
            number = raw_number
        elif isinstance(raw_number, str) and raw_number.strip().isdigit():
            number = int(raw_number.strip())
        else:
            raise ValueError("Translation response identifiers must be integers.")
        if number in translations_by_number:
            raise ValueError(
                f"Translation response repeated subtitle identifier {number}."
            )
        if number not in expected_numbers:
            raise ValueError(
                f"Translation response returned unexpected subtitle identifier {number}."
            )
        if not isinstance(item["text"], str):
            raise ValueError(
                f"Translation text for subtitle {number} must be a string."
            )
        translated_text = split_speaker_label(item["text"].strip())[1]
        if not translated_text:
            if no_remove_subtitles:
                raise ValueError(
                    f"Translation text for subtitle {number} is empty and subtitle removal is disabled."
                )
            translated_text = "[REMOVE]"
        translations_by_number[number] = translated_text
        raw_speaker = str(item.get("speaker") or "").strip()
        if raw_speaker:
            if (
                known_speakers is not None
                and raw_speaker.casefold() not in known_by_casefold
            ):
                raise ValueError(
                    f"Translation response returned unknown speaker ID {raw_speaker!r}."
                )
            speakers_by_number[number] = known_by_casefold.get(
                raw_speaker.casefold(), raw_speaker
            )
        else:
            speakers_by_number[number] = None

    missing = [
        number for number in expected_numbers if number not in translations_by_number
    ]
    if missing:
        raise ValueError(
            "Translation response omitted subtitle identifier(s): "
            + ", ".join(str(number) for number in missing)
            + "."
        )
    return (
        [translations_by_number[number] for number in expected_numbers],
        dict(glossary or {}),
        [speakers_by_number[number] for number in expected_numbers],
    )


def _source_window_ms(subtitle: Mapping[str, Any]) -> tuple[int, int]:
    raw_start = subtitle.get("start_ms")
    raw_end = subtitle.get("end_ms")
    if raw_start is None:
        raw_start = round(float(subtitle.get("start", 0.0)) * 1000)
    if raw_end is None:
        raw_end = round(float(subtitle.get("end", 0.0)) * 1000)
    return int(raw_start), int(raw_end)


def _validate_passage_group(
    group: list[int],
    block: list[dict[str, Any]],
    positions_by_id: Mapping[int, int],
) -> None:
    positions = [positions_by_id[cue_id] for cue_id in group]
    if positions != list(range(positions[0], positions[0] + len(positions))):
        raise ValueError("Translation passage cue_ids must form a contiguous group.")
    selected = [block[position] for position in positions]
    validate_logical_merge_pauses(selected)
    validate_turn_merge(selected)
    source_speakers = {
        str(subtitle.get("speaker") or "").strip().casefold() for subtitle in selected
    }
    if len(source_speakers) > 1:
        raise ValueError(
            "Translation passage groups cannot cross differing source speakers."
        )


def _source_speaker_for_group(
    group: list[int],
    block_by_id: Mapping[int, Mapping[str, Any]],
) -> str:
    for cue_id in group:
        speaker = str(block_by_id[cue_id].get("speaker") or "").strip()
        if speaker:
            return speaker
    return ""


def parse_translation_passage_items_details(
    items: list[dict[str, Any]],
    *,
    block: list[dict[str, Any]],
    known_speakers: set[str] | None = None,
    glossary: dict[str, str] | None = None,
    no_remove_subtitles: bool = False,
) -> tuple[list[str], dict[str, str], list[str], list[list[int]]]:
    """Validate grouped translation items for logical-passage input blocks."""
    expected_ids = [int(subtitle["index"]) for subtitle in block]
    if not isinstance(items, list):
        raise ValueError("Translation passage response must contain an array.")
    positions_by_id = {cue_id: position for position, cue_id in enumerate(expected_ids)}
    if len(positions_by_id) != len(expected_ids):
        raise ValueError("Translation source cue identifiers must be unique.")

    translations: list[str] = []
    speakers: list[str] = []
    source_groups: list[list[int]] = []
    covered: list[int] = []
    known_by_casefold = {
        speaker.casefold(): speaker for speaker in (known_speakers or set())
    }
    expected_position = 0
    for item_index, item in enumerate(items, start=1):
        if not isinstance(item, dict) or "text" not in item:
            raise ValueError(
                f"Translation passage item {item_index} must contain text and a cue identifier."
            )
        # Web/MCP schema instances may include the unused nullable identity
        # field with a value of None; treat that the same as an absent field.
        has_cue_id = item.get("cue_id") is not None
        has_cue_ids = item.get("cue_ids") is not None
        if has_cue_id == has_cue_ids:
            raise ValueError(
                f"Translation passage item {item_index} must contain exactly one of cue_id or cue_ids."
            )
        if has_cue_id:
            raw_id = item["cue_id"]
            if isinstance(raw_id, bool) or not isinstance(raw_id, int):
                raise ValueError(
                    f"Translation passage item {item_index} cue_id must be an integer."
                )
            group = [raw_id]
        else:
            raw_ids = item["cue_ids"]
            if not isinstance(raw_ids, list) or not raw_ids:
                raise ValueError(
                    f"Translation passage item {item_index} cue_ids must be a non-empty array."
                )
            if any(
                isinstance(value, bool) or not isinstance(value, int)
                for value in raw_ids
            ):
                raise ValueError(
                    f"Translation passage item {item_index} cue_ids must contain integers."
                )
            group = list(raw_ids)
        if len(set(group)) != len(group):
            raise ValueError(
                f"Translation passage item {item_index} repeats a cue identifier."
            )
        unknown = [cue_id for cue_id in group if cue_id not in positions_by_id]
        if unknown:
            raise ValueError(
                f"Translation passage item {item_index} references unknown cue ID(s): {unknown}."
            )
        # Groups must be emitted in source order, with no skipped or repeated
        # source positions.  This also rejects a later group that overlaps an
        # earlier one before the final coverage check below.
        if positions_by_id[group[0]] != expected_position:
            raise ValueError(
                "Translation passage items must cover input cues exactly once in order."
            )
        _validate_passage_group(group, block, positions_by_id)
        expected_position += len(group)
        covered.extend(group)

        if not isinstance(item["text"], str):
            raise ValueError(
                f"Translation text for passage {item_index} must be a string."
            )
        translated_text = split_speaker_label(item["text"].strip())[1]
        if not translated_text:
            if no_remove_subtitles:
                raise ValueError(
                    f"Translation text for passage {item_index} is empty and subtitle removal is disabled."
                )
            translated_text = "[REMOVE]"
        translations.append(translated_text)
        raw_speaker = str(item.get("speaker") or "").strip()
        if raw_speaker:
            if (
                known_speakers is not None
                and raw_speaker.casefold() not in known_by_casefold
            ):
                raise ValueError(
                    f"Translation response returned unknown speaker ID {raw_speaker!r}."
                )
            speakers.append(known_by_casefold.get(raw_speaker.casefold(), raw_speaker))
        else:
            speakers.append("")
        source_groups.append(group)

    if covered != expected_ids:
        raise ValueError(
            "Translation passage response must cover every input cue exactly once."
        )
    return translations, dict(glossary or {}), speakers, source_groups


def parse_translation_passage_response_details(
    response_text: str,
    *,
    block: list[dict[str, Any]],
    known_speakers: set[str] | None = None,
    glossary: dict[str, str] | None = None,
    no_remove_subtitles: bool = False,
) -> tuple[list[str], dict[str, str], list[str], list[list[int]]]:
    """Parse grouped translation JSON, including the native glossary formats."""
    translation_text, _separator, glossary_text = str(response_text or "").partition(
        "[GLOSSARY]"
    )
    payload = extract_json_payload(translation_text)
    response_glossary = merge_glossaries(
        glossary,
        parse_glossary_entries(glossary_text),
    )
    if isinstance(payload, dict):
        items = payload.get("translations")
        response_glossary = merge_glossaries(
            response_glossary,
            payload.get("glossary_updates"),
            payload.get("glossary"),
        )
    elif isinstance(payload, list):
        items = payload
    else:
        raise ValueError("Translation passage response must be an array or object.")
    if not isinstance(items, list):
        raise ValueError("Translation passage response must contain an array.")
    return parse_translation_passage_items_details(
        items,
        block=block,
        known_speakers=known_speakers,
        glossary=response_glossary,
        no_remove_subtitles=no_remove_subtitles,
    )


def _prompt_language_name(language: str, *, detect: bool = False) -> str:
    raw = str(language or "").strip()
    if detect or raw.lower() == "auto":
        return "the source language (detect it)"
    code = normalize_language_code(raw, default="")
    return LANGUAGE_DISPLAY_NAMES.get(code, raw or "the source language")


def build_translation_task_instructions(
    *,
    subtitle_count: int,
    source_language: str,
    target_language: str,
    translation_instructions: str = "",
    glossary: dict[str, str] | None = None,
    no_remove_subtitles: bool = False,
    timing_context_mode: str | None = None,
    include_timing_context: bool | None = None,
    substantial_gap_ms: int = 2000,
    known_speakers: set[str] | None = None,
    dispatch_result: bool = False,
    structured_context: bool = False,
    logical_passages: bool = False,
) -> str:
    """Build translation guidance without embedding source cue content."""

    mode = normalize_timing_context_mode(
        timing_context_mode,
        legacy_enabled=include_timing_context,
        default="none",
    )
    count_label = "batch.cue_count" if structured_context and dispatch_result else str(int(subtitle_count))
    prompt = TRANSLATION_PROMPT_TEMPLATE.format(
        source_lang=_prompt_language_name(source_language),
        target_lang=_prompt_language_name(target_language),
        subtitle_count=count_label,
        overlap_policy=(
            "Overlapping cues from different speakers can be legitimate simultaneous "
            "speech. Preserve meaningful speech; do not remove or mark any subtitle."
            if no_remove_subtitles
            else "Overlapping cues from different speakers can be legitimate simultaneous "
            "speech. Preserve meaningful speech. You may mark a very short, inconsequential "
            "interjection as `[REMOVE]` only when it obscures a longer utterance, and remove "
            "one copy of clearly duplicated near-identical ASR text that occupies the same "
            "time span."
        ),
        removal_policy=(
            "You MUST NOT remove any subtitles. Translate every subtitle, even if it contains filler words."
            if no_remove_subtitles
            else 'Translate every meaningful source cue. Use "[REMOVE]" only for an explicit non-speech artifact or a clearly duplicated ASR hallucination. Do not delete fillers, hesitation, or repetition during translation; source-language editorial cleanup belongs to the separate correction stage.'
        ),
        response_structure=(
            (
                "Return one typed result object with `kind` equal to `translation` and a `translations` array. "
                "The optional `glossary_updates` object contains only new terminology. "
                if dispatch_result
                else "Return a JSON array. "
            )
            + 'Each item uses either {"cue_id": 1, "text": "translated text"} for one passage '
            'or {"cue_ids": [1, 2], "text": "one combined translation"} for an adjacent merge. '
            "Use exactly one of `cue_id` or `cue_ids` per item. Return fewer items when merging."
            if logical_passages
            else (
                f"Return one typed result object with `kind` equal to `translation` "
                f"and a `translations` array containing exactly {count_label} "
                '`{"cue_id": 1, "text": "translated text"}` items. The optional '
                "`glossary_updates` object contains only new terminology."
                if dispatch_result
                else f"Return EXACTLY {count_label} items as "
                '`{"cue_id": 1, "text": "translated text"}` objects.'
            )
        ),
        identity_policy=(
            "Cover every supplied `cue_id` exactly once, in source order, either individually or in an adjacent `cue_ids` group. IDs identify logical passages in this stage's pinned input, not display cues or batch-local positions."
            if logical_passages
            else "You MUST preserve each `cue_id` exactly."
        ),
        phrasing_policy=(
            "Translate naturally and faithfully in the target language, preserving meaning, register, detail and terminology. Read across passage boundaries for context. Keep a boundary where its translated wording can still be assigned reliably; a passage may be a clause rather than a complete sentence."
            if logical_passages
            else "Choose fluent, idiomatic, concise translations designed for on-screen reading while maintaining accuracy, grammatical correctness in the target language, and the tone of the source."
        ),
        projection_policy=(
            "Display formatting and speech planning use these passages separately. Do not insert line breaks, compress the translation to fit subtitle cards, spell out numbers for TTS, or stretch the wording to fill a time window."
            if logical_passages
            else "Speech and TTS optimization is a separate downstream, reviewable layer; do not optimize this display translation for speech generation."
        ),
        output_only_instruction=(
            "Output only the typed result object described above."
            if dispatch_result
            else (
                "Output the translation JSON array, then optionally the [GLOSSARY] section."
                if glossary is not None
                else "Output only the translation JSON array."
            )
        ),
        validation_instruction=(
            "Return each input ID exactly once, in order. A merged group gets one complete text; never split a passage into separately timed outputs."
            if logical_passages
            else (
                f"Return exactly {count_label} translations inside the typed "
                "result object, preserving every supplied `cue_id`."
                if dispatch_result
                else f"Return exactly {count_label} subtitles with the same "
                "cue IDs as the input."
            )
        ),
        known_speakers_policy=(
            "Known speaker IDs are provided once in `task.known_speakers`; use "
            "only those IDs when correcting diarization. An empty list means "
            "speaker reassignment is unavailable. Omit `speaker` when none was "
            "supplied."
            if structured_context
            else (
                "If the discourse clearly reveals a diarization mistake, return "
                "a corrected `speaker` using only one of these known IDs: "
                + (
                    ", ".join(sorted(known_speakers, key=str.casefold))
                    if known_speakers
                    else "none (do not add speaker assignments)"
                )
                + ". Omit `speaker` when no speaker was supplied."
            )
        ),
        cue_context_policy=(
            "The optional `speaker` field is non-spoken evidence. Speaker IDs "
            "may change at ASR chunk seams: use the discourse to correct a "
            "likely mistake, but never copy it into translated text or invent "
            "an ID."
            if mode == "none"
            else (
                "The optional `speaker` field and "
                "`timing.overlap_with_previous_ms` are non-spoken evidence. "
                "Speaker IDs may change at ASR chunk seams: use the discourse "
                "to correct a likely mistake, but never copy context into "
                "translated text or invent an ID."
                if mode == "overlap_only"
                else "The optional `speaker` and `timing` objects are non-spoken "
                "evidence. Speaker IDs may change at ASR chunk seams: use the "
                "discourse to correct a likely mistake, but never copy context "
                "into translated text or invent an ID."
            )
        ),
    )
    if logical_passages:
        prompt += (
            "\n\nLogical passage policy:\n"
            "- A natural adjacent merge is welcome when target-language word order or idiom makes separate assignment awkward or unreliable. Do not force fragments to stay separate at the expense of fluency.\n"
            "- Merge only adjacent passages of the same speaker and the same source `turn_id`, in source order, without overlap. A turn boundary is hard even when a speaker override or an unnamed speaker would otherwise make the passages appear compatible. Do not merge merely because several passages form one sentence.\n"
            f"{logical_pause_instructions()}"
            "- A merge becomes one passage with the combined source start/end window. Its former internal timing boundary is discarded; original IDs are retained only for traceability."
        )
    if translation_instructions:
        prompt += (
            f"\n\nAdditional context and instructions:\n{translation_instructions}"
        )

    if mode == "full":
        gap_reference = (
            "`task.substantial_gap_ms`"
            if structured_context
            else f"{max(0, int(substantial_gap_ms))} ms"
        )
        prompt += (
            "\n\nTiming policy:\n"
            "- Each cue's optional `timing` object contains `start_ms`, `end_ms`, "
            "and its gap from or overlap with the preceding cue.\n"
            f"- A gap of at least {gap_reference} is a "
            "substantial audible pause: normally preserve a real clause or utterance boundary. "
            "Do not invent a rhetorical boundary from hesitation alone. "
            f"{'For logical passages, the bounded unfinished-phrase exception above takes precedence. ' if logical_passages else ''}\n"
            "- A shorter gap is not by itself a new utterance. Keep coherent "
            "same-speaker phrasing natural across ordinary cue boundaries."
        )
    elif mode == "overlap_only":
        prompt += (
            "\n\nTiming policy:\n"
            "- A cue has a `timing` object only when it overlaps the preceding "
            "cue. Treat that overlap as non-spoken evidence of simultaneous "
            "speech or a possible duplicated ASR seam."
        )

    if glossary is not None:
        prompt += "\n\n" + (
            STRUCTURED_GLOSSARY_INSTRUCTIONS_TRANSLATION
            if structured_context
            else GLOSSARY_INSTRUCTIONS_TRANSLATION.format(
                glossary=json.dumps(glossary, ensure_ascii=False, indent=2)
            )
        )

    return prompt


def build_translation_prompt(
    block: list[dict[str, Any]],
    *,
    source_language: str,
    target_language: str,
    translation_instructions: str = "",
    glossary: dict[str, str] | None = None,
    previous_response: str = "",
    next_block: list[dict[str, Any]] | None = None,
    no_remove_subtitles: bool = False,
    timing_context_mode: str | None = None,
    include_timing_context: bool | None = None,
    substantial_gap_ms: int = 2000,
    known_speakers: set[str] | None = None,
    context_after: int = 2,
    logical_passages: bool = False,
) -> str:
    mode = normalize_timing_context_mode(
        timing_context_mode,
        legacy_enabled=include_timing_context,
        default="none",
    )
    prompt = build_translation_task_instructions(
        subtitle_count=len(block),
        source_language=source_language,
        target_language=target_language,
        translation_instructions=translation_instructions,
        glossary=glossary,
        no_remove_subtitles=no_remove_subtitles,
        timing_context_mode=mode,
        substantial_gap_ms=substantial_gap_ms,
        known_speakers=known_speakers,
        logical_passages=logical_passages,
    )

    if previous_response:
        prompt += "\n" + CONTEXT_PROMPT_TEMPLATE.format(
            context_previous_response=previous_response
        )

    if next_block and context_after > 0:
        following = [
            cue
            for subtitle in next_block[:context_after]
            if (cue := subtitle_boundary_cue(subtitle)) is not None
        ]
        if following:
            prompt += (
                "\n\nFollowing source cues for continuity only; do not return "
                "translations for them:\n"
                + json.dumps(following, ensure_ascii=False)
            )

    subtitles = json.dumps(
        [
            subtitle_task_cue(
                subtitle,
                timing_context_mode=mode,
            )
            for subtitle in block
        ],
        ensure_ascii=False,
    )
    return f"{prompt}\n\nThe subtitles:\n{subtitles}"


def _coerce_completion_content_and_cost(result: Any) -> tuple[str, float, str]:
    if isinstance(result, str):
        return result, 0.0, ""
    content = str(getattr(result, "content", "") or "")
    cost = getattr(result, "cost", 0.0)
    try:
        normalized_cost = float(cost or 0.0)
    except (TypeError, ValueError):
        normalized_cost = 0.0
    return content, normalized_cost, str(getattr(result, "cost_source", "") or "")


def _completion_finish_reason(result: Any) -> str:
    return str(getattr(result, "finish_reason", "") or "").strip().lower()


def _merge_completion_usage(totals: dict[str, Any], result: Any) -> None:
    raw: Any = getattr(result, "usage", {})
    if hasattr(raw, "model_dump"):
        try:
            raw = raw.model_dump(mode="json")
        except TypeError:
            raw = raw.model_dump()
    normalized = llm_handler.normalize_usage_tokens(
        raw if isinstance(raw, dict) else {}
    )
    for key in (
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "cached_prompt_tokens",
        "uncached_prompt_tokens",
    ):
        totals[key] = int(totals.get(key) or 0) + int(normalized.get(key) or 0)


def translation_source_language(settings: dict[str, Any]) -> str:
    """Return the language the subtitles are translated from.

    The first concrete language among the source settings wins, so an
    automatic choice earlier in the list does not hide a language a later
    setting names. When the settings name no language but one of them asks
    for automatic detection, that choice is passed on as given, and English
    is assumed only when nothing is set at all.
    """

    values = [
        str(value).strip()
        for value in (
            settings.get("original_language"),
            settings.get("stt_language"),
            settings.get("whisper_language"),
        )
        if str(value or "").strip()
    ]
    return next(
        (value for value in values if value.lower() != "auto"),
        values[0] if values else "English",
    )


def translation_unit_key(
    unit: list[dict[str, Any]], *, logical_passages: bool = False
) -> str:
    """Return a stable key for a translation block or recovery split leaf."""
    indices = [int(subtitle["index"]) for subtitle in unit]
    if logical_passages:
        digest_input: object = {
            "logical_passages_version": 1,
            "source": [
                {
                    "index": int(subtitle["index"]),
                    "text": split_speaker_label(
                        str(subtitle.get("text") or "").strip()
                    )[1],
                    "start_ms": _source_window_ms(subtitle)[0],
                    "end_ms": _source_window_ms(subtitle)[1],
                    "speaker": str(subtitle.get("speaker") or "").strip().casefold(),
                }
                for subtitle in unit
            ],
        }
    else:
        digest_input = indices
    digest = hashlib.sha256(
        json.dumps(digest_input, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
    ).hexdigest()[:12]
    if logical_passages:
        return f"translation:logical:{indices[0]}-{indices[-1]}:{digest}"
    return f"translation:{indices[0]}-{indices[-1]}:{digest}"


@dataclass(slots=True)
class _TranslationUnitResult:
    translations: list[str]
    speakers: list[str]
    glossary: dict[str, str]
    context: str
    cost: float = 0.0
    response_count: int = 0
    provider_response_count: int = 0
    cost_sources: list[str] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    source_groups: list[list[int]] = field(default_factory=list)

    def merged_with(self, other: _TranslationUnitResult) -> _TranslationUnitResult:
        usage = dict(self.usage)
        for key, value in other.usage.items():
            usage[key] = int(usage.get(key) or 0) + int(value or 0)
        return _TranslationUnitResult(
            translations=[*self.translations, *other.translations],
            speakers=[*self.speakers, *other.speakers],
            glossary=merge_glossaries(self.glossary, other.glossary),
            context=other.context or self.context,
            cost=self.cost + other.cost,
            response_count=self.response_count + other.response_count,
            provider_response_count=(
                self.provider_response_count + other.provider_response_count
            ),
            cost_sources=list(dict.fromkeys([*self.cost_sources, *other.cost_sources])),
            usage=usage,
            source_groups=[*self.source_groups, *other.source_groups],
        )


def _restore_translation_unit(
    unit: list[dict[str, Any]],
    completed_units: Mapping[str, Mapping[str, Any]] | None,
    *,
    logical_passages: bool = False,
) -> _TranslationUnitResult | None:
    if not completed_units:
        return None
    key = translation_unit_key(unit, logical_passages=logical_passages)
    raw = completed_units.get(key)
    if raw is None or not isinstance(raw, Mapping):
        return None
    expected_indices = [int(subtitle["index"]) for subtitle in unit]
    try:
        if [int(value) for value in raw.get("original_indices", [])] != expected_indices:
            return None
    except (TypeError, ValueError):
        return None
    translations = raw.get("translations")
    speakers = raw.get("speakers")
    raw_source_groups = raw.get("source_groups")
    if logical_passages:
        if not isinstance(raw_source_groups, list):
            return None
        source_groups: list[list[int]] = []
        for group in raw_source_groups:
            if (
                not isinstance(group, list)
                or not group
                or any(
                    isinstance(value, bool) or not isinstance(value, int)
                    for value in group
                )
            ):
                return None
            source_groups.append(list(group))
        if [cue_id for group in source_groups for cue_id in group] != expected_indices:
            return None
        positions_by_id = {
            cue_id: position for position, cue_id in enumerate(expected_indices)
        }
        try:
            for group in source_groups:
                _validate_passage_group(group, unit, positions_by_id)
        except ValueError:
            return None
    else:
        source_groups = []
    expected_count = len(source_groups) if logical_passages else len(unit)
    if not isinstance(translations, list) or len(translations) != expected_count:
        return None
    if not isinstance(speakers, list) or len(speakers) != expected_count:
        return None
    normalized_translations = [str(text or "").strip() for text in translations]
    if any(not text for text in normalized_translations):
        return None
    try:
        cost = float(raw.get("cost") or 0.0)
        response_count = int(raw.get("response_count") or 0)
    except (TypeError, ValueError):
        return None
    raw_usage = raw.get("usage")
    return _TranslationUnitResult(
        translations=normalized_translations,
        speakers=[str(speaker or "").strip() for speaker in speakers],
        glossary=normalize_glossary(raw.get("glossary")),
        context=str(raw.get("context") or ""),
        cost=cost,
        response_count=response_count,
        provider_response_count=response_count,
        cost_sources=[
            str(source) for source in raw.get("cost_sources", []) if str(source or "")
        ],
        usage=dict(raw_usage) if isinstance(raw_usage, Mapping) else {},
        source_groups=source_groups,
    )


def _has_translation_descendant(
    unit: list[dict[str, Any]],
    completed_units: Mapping[str, Mapping[str, Any]] | None,
    *,
    logical_passages: bool = False,
) -> bool:
    if not completed_units:
        return False
    expected = [int(subtitle["index"]) for subtitle in unit]
    expected_set = set(expected)
    for key, raw in completed_units.items():
        if logical_passages and raw.get("_logical_passages_version") != 1:
            continue
        try:
            indices = [int(value) for value in raw.get("original_indices", [])]
        except (AttributeError, TypeError, ValueError):
            continue
        if (
            indices
            and len(indices) < len(expected)
            and set(indices).issubset(expected_set)
        ):
            if logical_passages:
                subunit = [item for item in unit if int(item["index"]) in set(indices)]
                if key != translation_unit_key(subunit, logical_passages=True):
                    continue
            return True
    return False


def translation_responses_to_srt(
    translated_responses: list[dict[str, Any]],
    original_srt: str,
    *,
    remove_marked_subtitles: bool = True,
    speaker_by_subtitle: Mapping[int, str] | None = None,
) -> str:
    original_segments = parse_srt(original_srt)
    segments_by_index = {segment.index: segment for segment in original_segments}
    translated_segments: list[SubtitleSegment] = []

    for response in translated_responses:
        translations = response.get("translation", [])
        indices = response.get("original_indices", [])
        response_speakers = response.get("speakers", [])
        explicit_groups = response.get("source_groups")
        if explicit_groups is None:
            groups = [[int(original_index)] for original_index in indices]
        else:
            if not isinstance(explicit_groups, list) or len(explicit_groups) != len(
                translations
            ):
                raise ValueError(
                    "Translation response source_groups must align with translations."
                )
            groups = explicit_groups
        pairs = (
            zip(translations, groups, strict=True)
            if explicit_groups is not None
            else zip(translations, groups, strict=False)
        )
        for position, (translated_text, group) in enumerate(pairs):
            if remove_marked_subtitles and str(translated_text).strip() == "[REMOVE]":
                continue
            if (
                not isinstance(group, list)
                or not group
                or any(isinstance(value, bool) for value in group)
            ):
                continue
            originals = [
                segments_by_index.get(int(original_index)) for original_index in group
            ]
            if any(original is None for original in originals):
                continue
            valid_originals = [
                original for original in originals if original is not None
            ]
            if not valid_originals:
                continue
            first_original = valid_originals[0]
            source_speaker = next(
                (
                    str(
                        (speaker_by_subtitle or {}).get(original.index)
                        or original.speaker
                        or ""
                    ).strip()
                    for original in valid_originals
                    if str(
                        (speaker_by_subtitle or {}).get(original.index)
                        or original.speaker
                        or ""
                    ).strip()
                ),
                "",
            )
            translated_segments.append(
                SubtitleSegment(
                    index=len(translated_segments) + 1,
                    start_ms=min(original.start_ms for original in valid_originals),
                    end_ms=max(original.end_ms for original in valid_originals),
                    text=str(translated_text).strip(),
                    speaker=str(
                        (
                            response_speakers[position]
                            if isinstance(response_speakers, list)
                            and position < len(response_speakers)
                            and response_speakers[position]
                            else None
                        )
                        or (speaker_by_subtitle or {}).get(first_original.index)
                        or source_speaker
                        or first_original.speaker
                        or ""
                    ).strip(),
                )
            )

    return compose_srt(translated_segments)


def _translation_logical_passage_rows(
    translated_responses: list[dict[str, Any]],
    original_srt: str,
    *,
    speaker_by_subtitle: Mapping[int, str] | None = None,
    remove_marked_subtitles: bool = True,
) -> list[dict[str, Any]]:
    """Return canonical raw translation rows with grouped source lineage."""
    original_segments = parse_srt(original_srt)
    segments_by_index = {segment.index: segment for segment in original_segments}
    rows: list[dict[str, Any]] = []
    for response in translated_responses:
        translations = response.get("translation", [])
        indices = response.get("original_indices", [])
        explicit_groups = response.get("source_groups")
        groups = (
            [[int(original_index)] for original_index in indices]
            if explicit_groups is None
            else explicit_groups
        )
        if not isinstance(groups, list) or len(groups) != len(translations):
            raise ValueError(
                "Translation response source_groups must align with translations."
            )
        response_speakers = response.get("speakers", [])
        for position, (translated_text, group) in enumerate(
            zip(translations, groups, strict=True)
        ):
            text = str(translated_text or "").strip()
            if remove_marked_subtitles and text == "[REMOVE]":
                continue
            if (
                not isinstance(group, list)
                or not group
                or any(isinstance(value, bool) for value in group)
            ):
                continue
            originals = [segments_by_index.get(int(value)) for value in group]
            if any(original is None for original in originals):
                continue
            valid_originals = [
                original for original in originals if original is not None
            ]
            if not valid_originals:
                continue
            first = valid_originals[0]
            returned_speaker = (
                str(response_speakers[position] or "").strip()
                if isinstance(response_speakers, list)
                and position < len(response_speakers)
                else ""
            )
            source_speaker = next(
                (
                    str(
                        (speaker_by_subtitle or {}).get(original.index)
                        or original.speaker
                        or ""
                    ).strip()
                    for original in valid_originals
                    if str(
                        (speaker_by_subtitle or {}).get(original.index)
                        or original.speaker
                        or ""
                    ).strip()
                ),
                "",
            )
            speaker = (
                returned_speaker
                or str((speaker_by_subtitle or {}).get(first.index) or "").strip()
                or source_speaker
                or first.speaker
                or ""
            )
            rows.append(
                {
                    "start_ms": min(original.start_ms for original in valid_originals),
                    "end_ms": max(original.end_ms for original in valid_originals),
                    "text": text,
                    "speaker": speaker,
                    "source_cue_ids": [int(value) for value in group],
                }
            )
    return rows


def translate_srt_content(
    srt_content: str,
    settings: dict[str, Any],
    translation_instructions: str = "",
    *,
    glossary: dict[str, str] | None = None,
    completion_func: Callable[..., Any] | None = None,
    cancel_event: Any | None = None,
    speaker_by_subtitle: Mapping[int, str] | None = None,
    progress_callback: ProgressCallback | None = None,
    completed_units: Mapping[str, Mapping[str, Any]] | None = None,
    on_unit_completed: UnitCompletedCallback | None = None,
) -> TranslationResult:
    logical_passages = settings.get("_logical_passages_version") == 1
    source_language = translation_source_language(settings)
    target_language = str(settings.get("target_language") or "en")
    char_limit = int(
        settings.get("char_limit")
        or settings.get("llm_char")
        or DEFAULT_LLM_CHAR_LIMIT
    )
    max_subtitles_per_call = max(
        1,
        int(
            settings.get("max_segments_per_batch")
            or settings.get("max_subtitles_per_call")
            or 40
        ),
    )
    use_context = bool(settings.get("context", True))
    try:
        raw_context_before = settings.get("context_before")
        context_before = max(
            0,
            min(20, int(8 if raw_context_before is None else raw_context_before)),
        )
    except (TypeError, ValueError):
        context_before = 8
    try:
        raw_context_after = settings.get("context_after")
        context_after = max(
            0,
            min(20, int(2 if raw_context_after is None else raw_context_after)),
        )
    except (TypeError, ValueError):
        context_after = 2
    no_remove_subtitles = bool(settings.get("no_remove_subtitles", False))
    timing_context_mode = timing_context_mode_from_settings(settings)
    try:
        configured_gap = settings.get(
            "substantial_gap_ms",
            settings.get("timing_context_gap_ms"),
        )
        substantial_gap_ms = max(
            0,
            int(
                2000
                if configured_gap is None or configured_gap == ""
                else configured_gap
            ),
        )
    except (TypeError, ValueError):
        substantial_gap_ms = 2000
    glossary_enabled = bool(settings.get("glossary_enabled", False))
    manual_glossary = normalize_glossary(settings.get("glossary")) if glossary_enabled else {}
    use_glossary = bool(glossary_enabled or glossary)
    active_glossary = (
        merge_glossaries(glossary, manual_glossary) if use_glossary else {}
    )
    try:
        workers = max(1, min(16, int(settings.get("llm_concurrent_calls") or 1)))
    except (TypeError, ValueError):
        workers = 1

    blocks = create_translation_blocks(
        srt_content,
        char_limit,
        source_language,
        max_subtitles_per_block=max_subtitles_per_call,
        speaker_by_subtitle=speaker_by_subtitle,
        substantial_gap_ms=substantial_gap_ms,
    )
    if not blocks:
        _report_progress(progress_callback, 1.0, "No subtitles require translation")
        return TranslationResult(
            "",
            [],
            active_glossary,
            cost=0.0,
            response_count=0,
            logical_passages=[] if logical_passages else None,
        )

    total_subtitles = sum(len(block) for block in blocks)
    completed_subtitle_ids: set[int] = set()
    progress_lock = Lock()
    checkpoint_lock = Lock()
    resolved = resolve_dubbing_llm_settings(settings, stage="translation")
    completion = completion_func or llm_handler.chat_completion_with_metadata
    translated_responses: list[dict[str, Any]] = []
    total_cost = 0.0
    response_count = 0
    cost_sources: list[str] = []
    usage: dict[str, Any] = {}
    known_speakers = {
        str(subtitle.get("speaker") or "").strip()
        for block in blocks
        for subtitle in block
        if str(subtitle.get("speaker") or "").strip()
    }
    try:
        structured_attempts = max(
            1,
            min(
                5,
                int(
                    settings.get("translation_structured_max_attempts")
                    or settings.get("llm_structured_max_attempts")
                    or DEFAULT_TRANSLATION_STRUCTURED_ATTEMPTS
                ),
            ),
        )
    except (TypeError, ValueError):
        structured_attempts = DEFAULT_TRANSLATION_STRUCTURED_ATTEMPTS
    try:
        recovery_split_depth = max(
            0,
            min(
                6,
                int(
                    str(
                        settings.get("translation_recovery_split_depth")
                        if settings.get("translation_recovery_split_depth") is not None
                        else DEFAULT_TRANSLATION_RECOVERY_SPLIT_DEPTH
                    )
                ),
            ),
        )
    except (TypeError, ValueError):
        recovery_split_depth = DEFAULT_TRANSLATION_RECOVERY_SPLIT_DEPTH

    def translate_block(
        index: int,
        block: list[dict[str, Any]],
        previous_context: str,
        glossary_snapshot: dict[str, str],
    ) -> _TranslationUnitResult:
        local_glossary = dict(glossary_snapshot)

        def update_local_glossary(new_values: object) -> None:
            nonlocal local_glossary
            if use_glossary:
                # Explicit manual entries are the user's decision and stay
                # authoritative over research/model-proposed additions.
                local_glossary = merge_glossaries(
                    local_glossary,
                    new_values,
                    manual_glossary,
                )

        def context_for(
            unit: list[dict[str, Any]],
            translations: list[str],
            speakers: list[str],
            source_groups: list[list[int]] | None = None,
        ) -> str:
            if context_before <= 0:
                return ""
            if source_groups:
                context_items = [
                    cue
                    for translated_text, speaker in list(
                        zip(translations, speakers, strict=True)
                    )[-context_before:]
                    if (
                        cue := subtitle_boundary_cue(
                            {"text": translated_text, "speaker": speaker}
                        )
                    )
                    is not None
                ]
            else:
                context_items = [
                    cue
                    for _subtitle, translated_text, speaker in list(
                        zip(unit, translations, speakers, strict=True)
                    )[-context_before:]
                    if (
                        cue := subtitle_boundary_cue(
                            {"text": translated_text, "speaker": speaker}
                        )
                    )
                    is not None
                ]
            return json.dumps(context_items, ensure_ascii=False)

        def report_unit_complete(unit: list[dict[str, Any]], *, restored: bool) -> None:
            expected_numbers = [int(subtitle["index"]) for subtitle in unit]
            with progress_lock:
                completed_subtitle_ids.update(expected_numbers)
                _report_progress(
                    progress_callback,
                    len(completed_subtitle_ids) / total_subtitles,
                    (
                        f"{'Restored' if restored else 'Translated'} "
                        f"{len(completed_subtitle_ids)} of {total_subtitles} subtitles"
                    ),
                )

        def translate_unit(
            unit: list[dict[str, Any]],
            *,
            previous_unit_context: str,
            next_context: list[dict[str, Any]] | None,
            label: str,
            split_depth: int = 0,
            carried_metrics: _TranslationUnitResult | None = None,
        ) -> _TranslationUnitResult:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("LLM translation was canceled.")
            restored = _restore_translation_unit(
                unit,
                completed_units,
                logical_passages=logical_passages,
            )
            if restored is not None:
                unknown_speakers = [
                    speaker
                    for speaker in restored.speakers
                    if speaker
                    and speaker.casefold()
                    not in {known.casefold() for known in known_speakers}
                ]
                if unknown_speakers:
                    raise ValueError(
                        f"Translation checkpoint {translation_unit_key(unit, logical_passages=logical_passages)} contains "
                        f"unknown speaker ID(s): {unknown_speakers}."
                    )
                update_local_glossary(restored.glossary)
                if carried_metrics is not None:
                    restored.cost += carried_metrics.cost
                    restored.response_count += carried_metrics.response_count
                    restored.provider_response_count += carried_metrics.provider_response_count
                    restored.cost_sources = list(
                        dict.fromkeys(
                            [*carried_metrics.cost_sources, *restored.cost_sources]
                        )
                    )
                    for key, value in carried_metrics.usage.items():
                        restored.usage[key] = int(restored.usage.get(key) or 0) + int(
                            value or 0
                        )
                report_unit_complete(unit, restored=True)
                return restored

            if len(unit) > 1 and _has_translation_descendant(
                unit, completed_units, logical_passages=logical_passages
            ):
                midpoint = len(unit) // 2
                left = unit[:midpoint]
                right = unit[midpoint:]
                left_result = translate_unit(
                    left,
                    previous_unit_context=previous_unit_context,
                    next_context=right,
                    label=f"{label}.1",
                    split_depth=split_depth + 1,
                    carried_metrics=carried_metrics,
                )
                right_result = translate_unit(
                    right,
                    previous_unit_context=left_result.context,
                    next_context=next_context,
                    label=f"{label}.2",
                    split_depth=split_depth + 1,
                )
                combined = left_result.merged_with(right_result)
                combined.context = context_for(
                    unit,
                    combined.translations,
                    combined.speakers,
                    combined.source_groups if logical_passages else None,
                )
                return combined

            metrics = carried_metrics or _TranslationUnitResult([], [], {}, "")
            prompt = build_translation_prompt(
                unit,
                source_language=source_language,
                target_language=target_language,
                translation_instructions=translation_instructions,
                glossary=local_glossary if use_glossary else None,
                previous_response=previous_unit_context if use_context else "",
                next_block=next_context if use_context else None,
                no_remove_subtitles=no_remove_subtitles,
                timing_context_mode=timing_context_mode,
                substantial_gap_ms=substantial_gap_ms,
                known_speakers=known_speakers,
                context_after=context_after,
                logical_passages=logical_passages,
            )
            expected_numbers = [int(subtitle["index"]) for subtitle in unit]
            last_error: ValueError | None = None
            cut_off = False

            for attempt in range(1, structured_attempts + 1):
                if cancel_event is not None and cancel_event.is_set():
                    raise llm_handler.interrupted_error(
                        llm_handler.completion_result_summary(
                            model=resolved.model_name,
                            cost=metrics.cost,
                            response_count=metrics.provider_response_count,
                            cost_sources=metrics.cost_sources,
                            usage=metrics.usage,
                        ),
                        "LLM translation was canceled.",
                    )
                request_number = metrics.response_count + 1
                with progress_lock:
                    _report_progress(
                        progress_callback,
                        len(completed_subtitle_ids) / total_subtitles,
                        (
                            f"Translating {label} — request {request_number}"
                            + (
                                f", validation attempt {attempt} of {structured_attempts}"
                                if attempt > 1
                                else ""
                            )
                        ),
                    )
                messages = [{"role": "user", "content": prompt}]
                if last_error is not None:
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "Your previous response was rejected because "
                                f"{last_error}. Return a complete replacement JSON array now. "
                                f"Include each identifier exactly once: {expected_numbers}. "
                                "Do not explain the correction."
                            ),
                        }
                    )
                completion_kwargs: dict[str, Any] = {
                    "messages": messages,
                    "model_name": resolved.model_name,
                    "llm_settings": resolved.llm_settings,
                }
                if completion_func is None:
                    completion_kwargs["cancel_event"] = cancel_event
                try:
                    result = completion(**completion_kwargs)
                except (llm_handler.LLMRequestError, InterruptedError) as error:
                    llm_handler.carry_completion_usage(
                        error,
                        llm_handler.completion_result_summary(
                            model=resolved.model_name,
                            cost=metrics.cost,
                            response_count=metrics.provider_response_count,
                            cost_sources=metrics.cost_sources,
                            usage=metrics.usage,
                        ),
                    )
                    raise
                content, cost, cost_source = _coerce_completion_content_and_cost(result)
                cut_off = _completion_finish_reason(result) == "length"
                _merge_completion_usage(metrics.usage, result)
                metrics.cost += cost
                metrics.response_count += 1
                metrics.provider_response_count += llm_handler._result_response_count(result)
                if cost_source and cost_source not in metrics.cost_sources:
                    metrics.cost_sources.append(cost_source)

                try:
                    if not content:
                        raise ValueError("the model returned an empty response")
                    if cut_off:
                        raise ValueError("the response was cut off by the token limit")
                    returned_speakers: Sequence[str | None]
                    if logical_passages:
                        (
                            translated_texts,
                            new_glossary,
                            returned_speakers,
                            source_groups,
                        ) = parse_translation_passage_response_details(
                            content,
                            block=unit,
                            known_speakers=known_speakers,
                            no_remove_subtitles=no_remove_subtitles,
                        )
                    else:
                        translated_texts, new_glossary, returned_speakers = (
                            parse_translation_response_details(
                                content,
                                expected_numbers=expected_numbers,
                                known_speakers=known_speakers,
                                no_remove_subtitles=no_remove_subtitles,
                            )
                        )
                        source_groups = []
                    if no_remove_subtitles and any(
                        str(text or "").strip().upper() == "[REMOVE]"
                        for text in translated_texts
                    ):
                        raise ValueError(
                            "subtitle removal is disabled for this translation"
                        )
                except ValueError as error:
                    last_error = error
                    if cut_off:
                        break
                    if attempt < structured_attempts:
                        logger.warning(
                            "Translation protocol attempt %d/%d failed for %s: %s",
                            attempt,
                            structured_attempts,
                            label,
                            error,
                        )
                        continue
                    break

                update_local_glossary(new_glossary)
                if logical_passages:
                    block_by_id = {
                        int(subtitle["index"]): subtitle for subtitle in unit
                    }
                    speakers = [
                        returned_speaker
                        or _source_speaker_for_group(
                            source_groups[position], block_by_id
                        )
                        for position, returned_speaker in enumerate(returned_speakers)
                    ]
                else:
                    speakers = [
                        returned_speaker or str(subtitle.get("speaker") or "").strip()
                        for subtitle, returned_speaker in zip(
                            unit, returned_speakers, strict=True
                        )
                    ]
                context_response = context_for(
                    unit,
                    translated_texts,
                    speakers,
                    source_groups if logical_passages else None,
                )
                unit_result = _TranslationUnitResult(
                    translations=translated_texts,
                    speakers=speakers,
                    glossary=new_glossary,
                    context=context_response,
                    cost=metrics.cost,
                    response_count=metrics.response_count,
                    cost_sources=metrics.cost_sources,
                    usage=metrics.usage,
                    source_groups=source_groups,
                )
                if on_unit_completed is not None:
                    payload = {
                        "version": 1,
                        "kind": "translation",
                        "original_indices": expected_numbers,
                        "translations": translated_texts,
                        "speakers": speakers,
                        "glossary": new_glossary,
                        "context": context_response,
                        "cost": unit_result.cost,
                        "response_count": unit_result.response_count,
                        "cost_sources": unit_result.cost_sources,
                        "usage": unit_result.usage,
                    }
                    if logical_passages:
                        payload["_logical_passages_version"] = 1
                        payload["source_groups"] = source_groups
                    with checkpoint_lock:
                        on_unit_completed(
                            translation_unit_key(
                                unit, logical_passages=logical_passages
                            ),
                            payload,
                        )
                report_unit_complete(unit, restored=False)
                return unit_result

            assert last_error is not None
            max_split_depth = max(recovery_split_depth, 1) if cut_off else recovery_split_depth
            if len(unit) > 1 and split_depth < max_split_depth:
                midpoint = len(unit) // 2
                left = unit[:midpoint]
                right = unit[midpoint:]
                logger.warning(
                    "Translation protocol remained invalid for %s; retrying as %d + %d subtitles.",
                    label,
                    len(left),
                    len(right),
                )
                left_result = translate_unit(
                    left,
                    previous_unit_context=previous_unit_context,
                    next_context=right,
                    label=f"{label}.1",
                    split_depth=split_depth + 1,
                    carried_metrics=metrics,
                )
                right_result = translate_unit(
                    right,
                    previous_unit_context=left_result.context,
                    next_context=next_context,
                    label=f"{label}.2",
                    split_depth=split_depth + 1,
                )
                combined = left_result.merged_with(right_result)
                combined.context = context_for(
                    unit,
                    combined.translations,
                    combined.speakers,
                    combined.source_groups if logical_passages else None,
                )
                return combined

            failure = ValueError(
                f"Failed to translate {label}: {last_error}."
                if cut_off
                else f"Failed to translate {label} after {structured_attempts} structured "
                f"response attempts: {last_error}"
            )
            llm_handler.carry_completion_usage(
                failure,
                llm_handler.completion_result_summary(
                    model=resolved.model_name,
                    cost=metrics.cost,
                    response_count=metrics.provider_response_count,
                    cost_sources=metrics.cost_sources,
                    usage=metrics.usage,
                ),
            )
            raise failure from last_error

        next_block = blocks[index + 1] if index < len(blocks) - 1 else None
        return translate_unit(
            block,
            previous_unit_context=previous_context,
            next_context=next_block,
            label=f"subtitle block {index + 1}",
        )

    def append_block_result(index: int, result: _TranslationUnitResult) -> str:
        nonlocal total_cost, response_count
        if use_glossary:
            merged = merge_glossaries(active_glossary, result.glossary, manual_glossary)
            active_glossary.clear()
            active_glossary.update(merged)
        total_cost += result.cost
        response_count += result.response_count
        for source in result.cost_sources:
            if source and source not in cost_sources:
                cost_sources.append(source)
        for key, value in result.usage.items():
            usage[key] = int(usage.get(key) or 0) + int(value or 0)
        translated_responses.append(
            {
                "translation": result.translations,
                "speakers": result.speakers,
                "new_glossary": "\n".join(
                    f"{key} = {value}" for key, value in result.glossary.items()
                ),
                "original_indices": [subtitle["index"] for subtitle in blocks[index]],
            }
        )
        if logical_passages:
            translated_responses[-1]["source_groups"] = [
                list(group) for group in result.source_groups
            ]
            translated_responses[-1]["_logical_passages_version"] = 1
        return result.context

    if workers == 1 or len(blocks) == 1:
        previous_response = ""
        for index, block in enumerate(blocks):
            previous_response = append_block_result(
                index,
                translate_block(index, block, previous_response, active_glossary),
            )
    else:
        base_glossary = dict(active_glossary)
        ordered: dict[int, _TranslationUnitResult] = {}
        executor = ThreadPoolExecutor(max_workers=min(workers, len(blocks)))
        futures = {
            executor.submit(translate_block, index, block, "", base_glossary): index
            for index, block in enumerate(blocks)
        }
        try:
            for future in as_completed(futures):
                ordered[futures[future]] = future.result()
        except BaseException as error:
            for future in futures:
                future.cancel()
            executor.shutdown(wait=True, cancel_futures=True)
            failures = (
                future.exception() for future in futures if not future.cancelled()
            )
            llm_handler.merge_failed_worker_usage(
                error, [failure for failure in failures if failure is not None]
            )
            raise
        else:
            executor.shutdown(wait=True)
        for index in range(len(blocks)):
            append_block_result(index, ordered[index])

    translated_srt = translation_responses_to_srt(
        translated_responses,
        srt_content,
        speaker_by_subtitle=speaker_by_subtitle,
    )
    translated_speakers: dict[int, str] = {}
    output_index = 0
    for response in translated_responses:
        response_speakers = response.get("speakers", [])
        for position, translated_text in enumerate(response.get("translation", [])):
            if (
                not str(translated_text or "").strip()
                or str(translated_text).strip() == "[REMOVE]"
            ):
                continue
            output_index += 1
            speaker = (
                str(response_speakers[position] or "").strip()
                if isinstance(response_speakers, list)
                and position < len(response_speakers)
                else ""
            )
            if speaker:
                translated_speakers[output_index] = speaker
    logical_rows = (
        _translation_logical_passage_rows(
            translated_responses,
            srt_content,
            speaker_by_subtitle=speaker_by_subtitle,
        )
        if logical_passages
        else None
    )
    return TranslationResult(
        srt_content=translated_srt,
        block_responses=translated_responses,
        glossary=active_glossary,
        cost=total_cost,
        response_count=response_count,
        cost_sources=tuple(cost_sources),
        usage=usage,
        speaker_by_subtitle=translated_speakers,
        logical_passages=logical_rows,
    )


def translate_srt_file_with_result(
    session_dir: str | os.PathLike[str],
    srt_file: str | os.PathLike[str],
    settings: dict[str, Any],
    translation_instructions: str = "",
    *,
    glossary: object | None = None,
    completion_func: Callable[..., Any] | None = None,
    cancel_event: Any | None = None,
    speaker_by_subtitle: Mapping[int, str] | None = None,
    progress_callback: ProgressCallback | None = None,
    completed_units: Mapping[str, Mapping[str, Any]] | None = None,
    on_unit_completed: UnitCompletedCallback | None = None,
) -> TranslationResult:
    session_path = Path(session_dir)
    srt_path = Path(srt_file)
    with srt_path.open("r", encoding="utf-8-sig") as handle:
        srt_content = handle.read()

    result = translate_srt_content(
        srt_content,
        settings,
        translation_instructions=translation_instructions,
        glossary=normalize_glossary(glossary) if glossary else None,
        completion_func=completion_func,
        cancel_event=cancel_event,
        speaker_by_subtitle=speaker_by_subtitle,
        progress_callback=progress_callback,
        completed_units=completed_units,
        on_unit_completed=on_unit_completed,
    )

    target_language = str(settings.get("target_language") or "en")
    output_path = session_path / f"{srt_path.stem}_{target_language}.srt"
    _write_text_atomic(output_path, result.srt_content)

    file_result = TranslationResult(
        srt_content=result.srt_content,
        block_responses=result.block_responses,
        glossary=result.glossary,
        cost=result.cost,
        response_count=result.response_count,
        output_path=str(output_path),
        cost_sources=result.cost_sources,
        usage=result.usage,
        speaker_by_subtitle=result.speaker_by_subtitle,
        logical_passages=result.logical_passages,
    )
    logger.info(
        "Translated subtitles written to %s (%d LLM response(s), cost %.6f).",
        output_path,
        file_result.response_count,
        file_result.cost,
    )
    return file_result


def translate_srt_content_deepl(
    srt_content: str,
    settings: dict[str, Any],
    auth_key: str,
    *,
    translator_factory: Callable[[str], Any] | None = None,
    speaker_by_subtitle: Mapping[int, str] | None = None,
    cancel_event: Any | None = None,
    progress_callback: ProgressCallback | None = None,
    completed_units: Mapping[str, Mapping[str, Any]] | None = None,
    on_unit_completed: UnitCompletedCallback | None = None,
) -> TranslationResult:
    logical_passages = settings.get("_logical_passages_version") == 1
    source_language = translation_source_language(settings)
    target_language = str(settings.get("target_language") or "en")
    char_limit = int(
        settings.get("char_limit")
        or settings.get("llm_char")
        or DEFAULT_LLM_CHAR_LIMIT
    )
    max_subtitles_per_call = max(
        1,
        int(
            settings.get("max_segments_per_batch")
            or settings.get("max_subtitles_per_call")
            or 40
        ),
    )
    configured_gap = settings.get(
        "substantial_gap_ms",
        settings.get("timing_context_gap_ms"),
    )
    try:
        substantial_gap_ms = max(
            0,
            int(2000 if configured_gap is None or configured_gap == "" else configured_gap),
        )
    except (TypeError, ValueError):
        substantial_gap_ms = 2000
    translation_blocks = create_translation_blocks(
        srt_content,
        char_limit,
        source_language,
        max_subtitles_per_block=max_subtitles_per_call,
        speaker_by_subtitle=speaker_by_subtitle,
        substantial_gap_ms=substantial_gap_ms,
    )
    translated_responses = translate_blocks_deepl(
        translation_blocks,
        source_language,
        target_language,
        auth_key,
        translator_factory=translator_factory,
        cancel_event=cancel_event,
        progress_callback=progress_callback,
        logical_passages=logical_passages,
        completed_units=completed_units,
        on_unit_completed=on_unit_completed,
    )
    source_segments = parse_srt(srt_content)
    return TranslationResult(
        srt_content=translation_responses_to_srt(
            translated_responses,
            srt_content,
            remove_marked_subtitles=False,
            speaker_by_subtitle=speaker_by_subtitle,
        ),
        block_responses=translated_responses,
        glossary={},
        cost=0.0,
        response_count=len(translated_responses),
        speaker_by_subtitle={
            output_index: speaker
            for output_index, segment in enumerate(source_segments, start=1)
            if (
                speaker := str(
                    (speaker_by_subtitle or {}).get(segment.index)
                    or segment.speaker
                    or ""
                ).strip()
            )
        },
        logical_passages=(
            _translation_logical_passage_rows(
                translated_responses,
                srt_content,
                speaker_by_subtitle=speaker_by_subtitle,
                remove_marked_subtitles=False,
            )
            if logical_passages
            else None
        ),
    )


def translate_srt_file_deepl_with_result(
    session_dir: str | os.PathLike[str],
    srt_file: str | os.PathLike[str],
    settings: dict[str, Any],
    *,
    auth_key: str | None = None,
    translator_factory: Callable[[str], Any] | None = None,
    speaker_by_subtitle: Mapping[int, str] | None = None,
    cancel_event: Any | None = None,
    progress_callback: ProgressCallback | None = None,
    completed_units: Mapping[str, Mapping[str, Any]] | None = None,
    on_unit_completed: UnitCompletedCallback | None = None,
) -> TranslationResult:
    session_path = Path(session_dir)
    srt_path = Path(srt_file)
    with srt_path.open("r", encoding="utf-8-sig") as handle:
        srt_content = handle.read()

    resolved_auth_key = str(
        auth_key
        or settings.get("deepl_api_key")
        or os.environ.get("DEEPL_API_KEY")
        or ""
    ).strip()
    result = translate_srt_content_deepl(
        srt_content,
        settings,
        resolved_auth_key,
        translator_factory=translator_factory,
        speaker_by_subtitle=speaker_by_subtitle,
        cancel_event=cancel_event,
        progress_callback=progress_callback,
        completed_units=completed_units,
        on_unit_completed=on_unit_completed,
    )

    target_language = str(settings.get("target_language") or "en")
    output_path = session_path / f"{srt_path.stem}_{target_language}.srt"
    _write_text_atomic(output_path, result.srt_content)

    file_result = TranslationResult(
        srt_content=result.srt_content,
        block_responses=result.block_responses,
        glossary=result.glossary,
        cost=result.cost,
        response_count=result.response_count,
        output_path=str(output_path),
        cost_sources=result.cost_sources,
        usage=result.usage,
        speaker_by_subtitle=result.speaker_by_subtitle,
        logical_passages=result.logical_passages,
    )
    logger.info(
        "Translated subtitles written to %s (%d DeepL response block(s)).",
        output_path,
        file_result.response_count,
    )
    return file_result
