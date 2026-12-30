"""Own audio.cpp speech request preparation and model language metadata."""

import base64
import io
import logging
import wave
from collections.abc import Callable, Mapping
from typing import Any, Protocol, TypeAlias

from .audio_cpp_catalogue import package_metadata as _package_metadata
from .audio_cpp_inventory_data import family_takes_reference_text
from .audio_cpp_model_metadata import ModelCatalog as ModelCatalog
from .audio_cpp_model_metadata import (
    _audio_cpp_model_metadata as _audio_cpp_model_metadata,
)
from .audio_cpp_parameters import (
    BUILDER_OWNED_OPTION_NAMES,
    FISH_AUDIO_TTS_TEXT_CHUNK_SIZE_DEFAULT,
    _normalize_option_aliases,
    host_path_option_names,
    request_parameters_for_family,
    request_parameters_for_model,
)
from .audio_cpp_segmentation import single_segment_options, validate_segment_text_window
from .espeak_english import prepare_english_for_espeak
from .preset_voice_metadata import (
    _LANGUAGES,
    kokoro_voice_language,
    language_default_voice,
    preferred_preset_voice,
)
from .spoken_numbers import spell_out_numbers
from .tts_provider_profiles import AUDIO_CPP_MODEL_DEFAULT_VOICES

ModelMetadataReader: TypeAlias = Callable[[str, dict], dict[str, object]]
ModelLanguageReader: TypeAlias = Callable[[str, object, dict | None], str]
ModelOptionsReader: TypeAlias = Callable[[dict[str, Any], str, str], dict[str, Any] | None]
ModelOptionsValidator: TypeAlias = Callable[[str, Mapping[str, Any]], dict[str, Any]]

_TTS_FORBIDDEN_LEGACY_OPTIONS = {
    "lfm2_audio": {
        "audio_chunk_mode",
        "audio_chunk_seconds",
        "audio_chunk_duration_sec",
        "text_temperature",
        "text_top_k",
        "stream_frames_per_event",
    },
    "dots_tts": {"use_xvector", "vocoder_merge_steps"},
    "higgs_audio_tts": {"repetition_penalty"},
    "voxtral_tts": {"instruction", "instruct", "instructions", "reference_text"},
    "fish_drama3": {
        "encode_reference_only",
        "references",
        "multi_reference_cond",
        "previous_takes",
        "previous_takes_file",
    },
    "plapre": {
        "word_duration_frames",
        "pronunciations",
        "edit_start_frame",
        "edit_end_frame",
        "context_text",
        "context_audio_file",
        "same_speaker",
    },
    "ming3_audio": {"system_prompt", "enable_thinking", "prompt", "max_tokens"},
}
# These runtimes reject even a neutral global speed as a style condition.
# Keep this scoped to verified contracts; other families can consume speed.
_UNSUPPORTED_SPEED_FAMILIES = {
    "breeze_tts": "Breeze",
    "voxcpm2": "VoxCPM2",
    "pocket_tts": "PocketTTS",
    "voxtral_tts": "Voxtral",
    "fish_drama3": "Drama 3",
    "plapre": "Plapre 3",
    "xtts_v2": "XTTS v2",
    "gradium_phonon": "Gradium Phonon",
    "ming3_audio": "Ming3 Audio",
    # Their specs have no speed option.
    "libra_tts": "Libra-TTS",
    "irodori_tts_v5": "Irodori-TTS v5",
    "longcat_audiodit2": "LongCat-AudioDiT2",
}
_MING3_TTS_VOICES = frozenset({"US_Emma", "US_James", "UK_George", "UK_Charlotte"})
_MANAGED_REFERENCE_PATH_OPTIONS = {
    "voice_samples",
    "speaker_embedding_file",
    "reference_codes_file",
}
_LINKED_REFERENCE_TRANSCRIPT_FAMILIES = {
    "f5_tts": "F5-TTS",
    "glm_tts": "GLM-TTS",
    "zipvoice": "ZipVoice",
    "outetts": "OuteTTS",
    "kitten_tts2": "KittenTTS2",
    # The server answers 400 without the transcript.
    "voxmel_tts": "VoxMel",
    "m5_tts": "M5-TTS VoiceClone",
    # The server refuses inline reference audio without it (500).
    # The catalogue and a running server name this family differently.
    "fish_audio": "Fish Audio S2 Pro",
    "fish_audio_s2": "Fish Audio S2 Pro",
    "breeze_tts": "Breeze",
    "fish_drama3": "Drama 3",
    "reverb": "Reverb-TTS",
    "longcat_audiodit2": "LongCat-AudioDiT2",
}


_LOGGER = logging.getLogger(__name__)


def _forwardable_legacy_options(family: str, model: str, options: dict[str, Any]) -> dict[str, Any]:
    """Keep the raw option names a model declares, plus those the builder owns.

    A path-typed option is refused, never sent: audio.cpp would read or write
    that file on the server, and a value saved earlier is refused too. A name
    that another family types as a path is refused unless this model declares
    it. Any other name the model does not declare is dropped with a line in the
    log.
    """

    declared = request_parameters_for_model(family, model)
    host_paths = host_path_option_names(family)
    server_paths = host_path_option_names()
    forwarded: dict[str, Any] = {}
    for key, value in options.items():
        name = str(key)
        if name.strip().casefold() in _VOICE_REFERENCE_OPTION_KEYS:
            # Refused with a reason here, as before; the rest is the filter below.
            _forwardable_voice_reference(value, f"option '{key}'")
        if name in host_paths or (name in server_paths and name not in declared):
            raise ValueError(f"Unknown audio.cpp option '{name}' for family '{family}'.")
        if name in declared or (name in BUILDER_OWNED_OPTION_NAMES and name not in server_paths):
            forwarded[key] = value
            continue
        _LOGGER.info(
            "Not sending audio.cpp option '%s' for %s: not declared by this model.", name, model
        )
    return forwarded


def _request_options(tts_settings: Mapping[str, Any], model: str) -> Mapping[str, Any]:
    """The options a request for ``model`` starts from.

    Options saved for the selected model replace the legacy ones altogether.
    """
    model_settings = tts_settings.get("audio_cpp_model_settings")
    if isinstance(model_settings, dict) and model in model_settings:
        options = model_settings[model]
    else:
        options = tts_settings.get("audio_cpp_options")
        if options is None:
            options = tts_settings.get("options")
    return options if isinstance(options, dict) else {}


def _ultimate_clone_selected(options: Mapping[str, Any]) -> bool:
    return str(options.get("ultimate_clone")).strip().lower() in {"true", "1"}


def requires_reference_transcript(
    family: object, tts_settings: Mapping[str, Any], model: str
) -> bool:
    """Whether a request with a linked recording is refused without its transcript."""
    normalized = str(family or "").strip().lower()
    if normalized == "voxcpm2":
        return _ultimate_clone_selected(_request_options(tts_settings, model))
    return normalized in _LINKED_REFERENCE_TRANSCRIPT_FAMILIES or normalized == "omnivoice"


def typed_reference_text(tts_settings: Mapping[str, Any], model: str) -> str:
    """The transcript typed into the legacy options, which counts as the recording's own."""
    model_settings = tts_settings.get("audio_cpp_model_settings")
    if isinstance(model_settings, dict) and model in model_settings:
        return ""
    return str(_request_options(tts_settings, model).get("reference_text") or "").strip()


_AUK_GENERATOR_MODEL_IDS = frozenset(
    {
        "auk_base_f16",
        "auk_base_f32",
        "auk_base_q8_0",
        "auk_flash_f16",
        "auk_flash_f32",
        "auk_flash_q8_0",
    }
)


# Its makers advise about ten seconds. With 13 and 15 s it read the last words
# of the recording before every passage; with up to 11.4 s it did not, or rarely.
_OUTETTS_REFERENCE_SECONDS = 12.0

# Supertonic's indexer has no entry for these (it fails the whole passage).
# Only the request changes: the project's text and captions keep theirs.
_SUPERTONIC_CHARACTERS = str.maketrans(
    {
        **dict.fromkeys("\u201e\u201c\u201d\u00ab\u00bb", '"'),
        **dict.fromkeys("\u201a\u2018\u2019\u2039\u203a", "'"),
        "\u7156": "\u6696",
    }
)


def _missing_transcript_remedy(tts_settings: Mapping[str, Any]) -> str:
    """Name the voice as the library shows it when the project's saved copy knows."""
    binding = tts_settings.get("_project_speech_binding")
    name = str(
        (binding.get("display_name") if isinstance(binding, Mapping) else None)
        or tts_settings.get("speaker")
        or tts_settings.get("voice")
        or ""
    ).strip()
    if not name:
        return ""
    return (
        f" '{name}' was used without one. Review its transcript in the voice library or "
        "choose another voice, then start a new generation run or preview."
    )


def _reject_known_unsupported_options(
    family: str, model_id: str, options: Mapping[str, Any]
) -> None:
    normalized = str(family or "").strip().lower()
    forbidden = _MANAGED_REFERENCE_PATH_OPTIONS | _TTS_FORBIDDEN_LEGACY_OPTIONS.get(
        normalized, set()
    )
    family_parameters = request_parameters_for_family(normalized)
    model_parameters = request_parameters_for_model(normalized, model_id)
    forbidden |= family_parameters.keys() - model_parameters.keys()
    for key in sorted(forbidden.intersection(options)):
        raise ValueError(f"Unknown audio.cpp option '{key}' for family '{family}'.")


def _magpie_voice_id(voice: str) -> str:
    """Return audio.cpp's name for a Magpie voice from Pandrator's catalogue.

    The catalogue keeps NVIDIA's locale-qualified names, such as
    ``Magpie-Multilingual.DE-DE.John Van Stan``, so voices sort by language
    and saved settings stay valid. audio.cpp knows only the five speakers by
    first name (Aria, Jason, John, Leo, Sofia) or by index; any other value
    fails the request. The language travels separately, and a legacy emotion
    suffix has no audio.cpp counterpart.
    """

    parts = voice.split(".")
    if len(parts) >= 3 and parts[0] == "Magpie-Multilingual":
        voice = parts[2]
    return voice.split(" ", 1)[0]


_VOICE_REFERENCE_OPTION_KEYS = frozenset(
    {"voice_ref", "ref_audio", "reference_audio", "speaker_wav", "audio_sample"}
)
_INLINE_AUDIO_KEYS = frozenset({"type", "data"})


def _forwardable_voice_reference(reference: Any, field: str) -> Any:
    """Send audio.cpp only the one reference form Pandrator writes.

    Pandrator links a reference as ``{"type": "base64", "data":
    "data:audio/...;base64,..."}``. audio.cpp may read a path or fetch a URL
    on its own host, so every other form (a path, a URL, an identifier, an
    unknown field) is refused rather than passed through.
    """
    if reference is None or reference == "" or reference == {}:
        return reference
    if isinstance(reference, Mapping):
        data = reference.get("data")
        if (
            str(reference.get("type") or "").strip().casefold() == "base64"
            and set(reference) <= _INLINE_AUDIO_KEYS
            and isinstance(data, str)
            and data.strip().casefold().startswith("data:audio/")
        ):
            return reference
    raise ValueError(
        f"audio.cpp {field} must be a voice recording linked in Pandrator. "
        "File paths, URLs and other reference forms are refused."
    )


def _has_managed_wav_reference(reference: Any) -> bool:
    if not isinstance(reference, dict) or not reference:
        return False
    data = reference.get("data")
    return (
        str(reference.get("type") or "").strip().casefold() == "base64"
        and isinstance(data, str)
        and data.casefold().startswith("data:audio/wav;base64,")
    )


def _managed_wav_seconds(reference: Any) -> float | None:
    if not _has_managed_wav_reference(reference):
        return None
    try:
        content = base64.b64decode(reference["data"].split(",", 1)[1])
        with wave.open(io.BytesIO(content), "rb") as recording:
            return recording.getnframes() / recording.getframerate()
    except (ValueError, EOFError, ZeroDivisionError, wave.Error):
        return None


def takes_common_speed(family: str) -> bool:
    """Whether the speed set for every service reaches this audio.cpp family."""
    return family not in _UNSUPPORTED_SPEED_FAMILIES and family != "ming3_tts"


def left_out_speed_note(tts_settings: Mapping[str, Any], family: str, model: str) -> str:
    """What to say when the project's speed does not reach the chosen model.

    Only the speed set for every service is left out. One given for this model
    (``audio_cpp_speed``, its options) is still refused when the request is built.
    """
    speed = tts_settings.get("speed")
    model_settings = tts_settings.get("audio_cpp_model_settings")
    if (
        takes_common_speed(family)
        or speed in (None, "", 1)
        or tts_settings.get("audio_cpp_speed") not in (None, "")
        or (isinstance(model_settings, Mapping) and model in model_settings)
    ):
        return ""
    if family == "ming3_tts":
        return (
            f"Speed {speed} is left out: Ming3 TTS takes Slow, Medium or Fast instead, "
            "as Speed under Model tuning."
        )
    name = _UNSUPPORTED_SPEED_FAMILIES[family]
    return f"Speed {speed} is left out: {name} has no speed control and speaks at its own pace."


def _omit_neutral_speed(fields: dict[str, Any], family_name: str) -> None:
    speed = fields.pop("speed", None)
    if speed is not None and (
        isinstance(speed, bool) or not isinstance(speed, (int, float)) or speed != 1
    ):
        raise ValueError(
            f"{family_name} speed is unsupported; only the neutral value 1 is allowed."
        )


def _ming3_tts_template(options: Mapping[str, Any], voice: str, instructions: str) -> str:
    groups = [
        name
        for name, keys in (
            ("basic", ("speed", "pitch", "volume")),
            ("emotion", ("emotion",)),
            ("dialect", ("dialect",)),
        )
        if any(str(options.get(key) or "").strip() for key in keys)
    ]
    if voice:
        if voice not in _MING3_TTS_VOICES:
            raise ValueError(
                "Ming3 TTS voice must be one of: US_Emma, US_James, UK_George, UK_Charlotte."
            )
        groups.append("ip")
    if instructions.strip():
        groups.append("voice_design")
    if len(groups) > 1:
        raise ValueError(
            "Ming3 TTS accepts one conditioning mode per request; choose basic controls, "
            "emotion, dialect, a preset voice, or directions."
        )
    return groups[0] if groups else "tts"


def _require_auk_duration_without_reference(
    tts_settings: Mapping[str, Any],
    model: str,
    family: str,
    linked_reference: bool,
    validate_options: ModelOptionsValidator,
) -> None:
    if family != "auk" or model.casefold() not in _AUK_GENERATOR_MODEL_IDS or linked_reference:
        return

    model_settings = tts_settings.get("audio_cpp_model_settings")
    selected = model_settings.get(model) if isinstance(model_settings, dict) else None
    if isinstance(model_settings, dict) and model in model_settings:
        duration_value = selected.get("duration_sec") if isinstance(selected, dict) else None
    else:
        raw_options = tts_settings.get("audio_cpp_options")
        if raw_options is None:
            raw_options = tts_settings.get("options")
        duration_value = raw_options.get("duration_sec") if isinstance(raw_options, dict) else None

    message = (
        "AuK generation without linked reference audio requires a finite positive "
        "options.duration_sec."
    )
    try:
        validated = validate_options(family, {"duration_sec": duration_value})
        duration = validated["duration_sec"]
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(message) from exc
    if duration <= 0:
        raise ValueError(message)


class CompiledPerformanceProjection(Protocol):
    @property
    def input(self) -> str: ...

    @property
    def instructions(self) -> str: ...

    @property
    def request_options(self) -> Mapping[str, object]: ...


PerformanceCompiler: TypeAlias = Callable[[str, dict, dict], CompiledPerformanceProjection]
PerformanceCompilerLoader: TypeAlias = Callable[[], PerformanceCompiler]


_AUDIO_CPP_QWEN_LANGUAGE_NAMES = {
    "en": "English",
    "zh": "Chinese",
    "ja": "Japanese",
    "ko": "Korean",
    "de": "German",
    "fr": "French",
    "ru": "Russian",
    "pt": "Portuguese",
    "es": "Spanish",
    "it": "Italian",
}
# Native request tags in audio.cpp v0.7.2's FireRedTTS3 tokenizer_text.cpp.
_AUDIO_CPP_FIRERED_LANGUAGE_NAMES = {
    **_AUDIO_CPP_QWEN_LANGUAGE_NAMES,
    "yue": "Cantonese",
    "ar": "Arabic",
    "tr": "Turkish",
    "id": "Indonesian",
    "nl": "Dutch",
    "vi": "Vietnamese",
    "uk": "Ukrainian",
    "th": "Thai",
    "pl": "Polish",
    "ro": "Romanian",
    "el": "Greek",
    "cs": "Czech",
    "fi": "Finnish",
    "hi": "Hindi",
}
_AUDIO_CPP_FIRERED_DIALECTS = (
    "ZH_Anhui",
    "ZH_Fujian",
    "ZH_Gansu",
    "ZH_Guizhou",
    "ZH_Hebei",
    "ZH_Henan",
    "ZH_Hubei",
    "ZH_Hunan",
    "ZH_Jiangxi",
    "ZH_Liaoning",
    "ZH_Minnan",
    "ZH_Ningxia",
    "ZH_Shaanxi",
    "ZH_Shandong",
    "ZH_Shanghai",
    "ZH_Shanxi",
    "ZH_Sichuan",
    "ZH_Tianjin",
    "ZH_Wenzhou",
    "ZH_Wu",
    "ZH_Yunnan",
)


def _audio_cpp_language(
    model: str,
    language: object,
    endpoint: dict | None = None,
    *,
    model_metadata: ModelMetadataReader,
) -> str:
    from .tts_language_preflight import validate_tts_language

    raw_language = str(language or "").strip()
    normalized = raw_language.lower().replace("_", "-")
    metadata = model_metadata(model, endpoint or {})
    family = str(metadata.get("family") or "").strip().lower()
    validation_endpoint = dict(endpoint or {})
    validation_endpoint.setdefault("id", "audio_cpp")
    validation_endpoint.setdefault("adapter", "audio_cpp")
    try:
        validated = validate_tts_language(
            {"service": "audio.cpp", "xtts_model": model, "language": language},
            endpoint=validation_endpoint,
        )
    except ValueError as exc:
        supported = metadata.get("supported_languages")
        if family == "pocket_tts" and supported == ["en"]:
            raise ValueError(
                "The selected PocketTTS package is English-only. "
                "Select a model package matching the requested language."
            ) from exc
        raise ValueError(
            f"audio.cpp model '{model}' does not support language '{language}'."
        ) from exc
    canonical = validated["language"]
    native_language = validated["native_language"]
    native_dialect = next(
        (tag for tag in _AUDIO_CPP_FIRERED_DIALECTS if tag.lower().replace("_", "-") == normalized),
        None,
    )
    if not canonical or canonical == "auto":
        return ""
    iso = str(native_language).split("-", 1)[0]
    if family in {
        "fish_audio_s2",
        "fish_audio",
        "fish_drama3",
        "plapre",
        "voxcpm2",
        "breeze_tts",
        "cosyvoice3",
    }:
        # These sessions infer language from text; a hint is not consumed.
        return ""
    if family in {"moss_voicegen", "moss_tts_v15"}:
        # Both read a full language name; MOSS-TTS v1.5 does not understand codes.
        names = {"en": "English", "zh": "Chinese"}
        return names.get(iso, str(native_language))
    if family == "pocket_tts":
        # Pocket's language belongs to the loaded model package, not a request.
        return ""
    if family == "magpie_tts":
        # Keep supported regional Arabic tokenizers instead of collapsing to ar.
        regional = {
            "ar-ae": "ar-AE",
            "ar-sa": "ar-SA",
            "ar-msa": "ar-MSA",
            "pt-br": "pt-BR",
            "pt-brasil": "pt-BR",
        }
        return regional.get(canonical, iso)
    if family in {"qwen3_tts", "fireredtts3"}:
        if family == "fireredtts3":
            if native_dialect:
                return native_dialect
            names = _AUDIO_CPP_FIRERED_LANGUAGE_NAMES
        else:
            names = _AUDIO_CPP_QWEN_LANGUAGE_NAMES
        named = next((name for name in names.values() if name.lower() == canonical), None)
        result = named or names.get(iso)
        if result:
            return result
        return str(native_language)
    if family == "kokoro_tts":
        return str(canonical)
    if family == "xtts_v2" and iso == "zh":
        return "zh-cn"
    return iso


def _audio_cpp_selected_model_options(
    tts_settings: dict[str, Any],
    model: str,
    family: str,
    *,
    validate_options: ModelOptionsValidator,
) -> dict[str, Any] | None:
    """Resolve an exact model override; null explicitly selects model defaults.

    An absent model inherits normally. A null entry replaces the whole inherited
    map during settings resolution and remains authoritative over legacy tuning.
    """

    model_settings = tts_settings.get("audio_cpp_model_settings")
    if not isinstance(model_settings, dict) or model not in model_settings:
        return None
    selected = model_settings.get(model)
    if selected is None:
        return {}
    if not isinstance(selected, dict):
        raise ValueError("audio.cpp model settings must be an object or null for model defaults.")
    normalized_selected = _normalize_option_aliases(family, selected)
    model_parameters = request_parameters_for_model(family, model)
    for key in normalized_selected:
        if key not in model_parameters:
            raise ValueError(f"Unknown audio.cpp option '{key}' for family '{family}'.")
    return validate_options(family, normalized_selected)


def _build_audio_cpp_audio_payload(
    text: str,
    tts_settings: dict,
    endpoint: dict,
    *,
    model_metadata: ModelMetadataReader,
    model_language: ModelLanguageReader,
    selected_model_options: ModelOptionsReader,
    validate_options: ModelOptionsValidator,
    get_performance_compiler: PerformanceCompilerLoader,
) -> dict:
    """Build audio.cpp's direct HTTP speech request."""

    model = str(
        tts_settings.get("xtts_model")
        or tts_settings.get("model")
        or endpoint.get("default_model")
        or ""
    ).strip()
    if not model:
        raise ValueError("Select one of the model IDs configured in the audio.cpp server.")

    metadata = model_metadata(model, endpoint)
    if (
        metadata.get("entry_role") == "component"
        or _package_metadata(model).get("entry_role") == "component"
    ):
        raise ValueError(f"audio.cpp package '{model}' is a component, not a speech model.")
    voice_mode = str(metadata.get("voice_mode") or "cloning").lower()
    is_design = voice_mode == "design"
    is_prebuilt = voice_mode == "prebuilt"
    family = str(metadata.get("family") or "").lower()
    raw_voice_ref = tts_settings.get("audio_cpp_voice_ref")
    linked_reference = isinstance(raw_voice_ref, dict) and bool(raw_voice_ref)
    reference_text = str(tts_settings.get("audio_cpp_reference_text") or "").strip()
    if (
        family == "moss_ttsd"
        and linked_reference
        and reference_text
        and not reference_text.startswith("[S1]")
    ):
        reference_text = f"[S1] {reference_text}"
    if family == "index_tts2" and not _has_managed_wav_reference(raw_voice_ref):
        raise ValueError("IndexTTS2 requires a linked WAV reference audio file.")
    if family == "xtts_v2" and not _has_managed_wav_reference(raw_voice_ref):
        raise ValueError("XTTS v2 requires a linked WAV reference audio file.")
    if family == "outetts":
        seconds = _managed_wav_seconds(raw_voice_ref)
        if seconds is not None and seconds > _OUTETTS_REFERENCE_SECONDS:
            raise ValueError(
                f"OuteTTS needs a voice recording of about ten seconds; this one has "
                f"{seconds:.0f}. With a longer one it reads the end of the recording "
                "before your text. Use a shorter recording with its transcript."
            )
    if family == "vibevoice" and not linked_reference:
        # No built-in voices: audio.cpp refuses a voice name, and with no
        # reference at all the voice would change from block to block.
        raise ValueError(
            "VibeVoice has no built-in voices and requires a linked reference recording."
        )
    if (
        family in {"ming3_tts", "ming3_audio"}
        and linked_reference
        and not _has_managed_wav_reference(raw_voice_ref)
    ):
        name = "Ming3 TTS" if family == "ming3_tts" else "Ming3 Audio"
        raise ValueError(f"{name} requires a linked WAV reference audio file.")
    legacy_reference_text = typed_reference_text(tts_settings, model)
    if (
        family in {"ming3_tts", "ming3_audio"}
        and not linked_reference
        and (reference_text or legacy_reference_text)
    ):
        name = "Ming3 TTS" if family == "ming3_tts" else "Ming3 Audio"
        raise ValueError(f"{name} reference text requires linked reference audio.")
    if (
        linked_reference
        and not reference_text
        and not legacy_reference_text
        and not is_design
        and not is_prebuilt
        and family in _LINKED_REFERENCE_TRANSCRIPT_FAMILIES
    ):
        if family == "kitten_tts2":
            raise ValueError(
                "KittenTTS2 voice cloning requires a matching reference transcript."
                + _missing_transcript_remedy(tts_settings)
            )
        family_name = _LINKED_REFERENCE_TRANSCRIPT_FAMILIES[family]
        raise ValueError(
            f"{family_name} linked voice references require a matching reference transcript."
            + _missing_transcript_remedy(tts_settings)
        )
    if (
        family == "moss_tts_nano"
        and not linked_reference
        and (reference_text or legacy_reference_text)
    ):
        raise ValueError("MOSS-TTS-Nano reference text requires linked reference audio.")
    _require_auk_duration_without_reference(
        tts_settings,
        model,
        family,
        linked_reference,
        validate_options,
    )
    if family == "lfm2_audio" and "_jp_" in model.casefold():
        if any(str(tts_settings.get(key) or "").strip() for key in ("speaker", "voice")):
            raise ValueError(
                "The Japanese LFM checkpoint uses its built-in voice; clear the selected voice."
            )
    if voice_mode in {"unknown", "none"}:
        raise ValueError(
            f"audio.cpp model '{model}' has no verified speech request contract. "
            "Refresh the catalogue or choose a documented speech model."
        )

    payload: dict[str, Any] = {
        "model": model,
        "input": text,
        "response_format": "wav",
    }
    voice = str(tts_settings.get("speaker") or tts_settings.get("voice") or "").strip()
    if voice and not is_design and family not in {"magpie_tts", "neutts"}:
        payload["voice"] = voice

    raw_language = str(
        tts_settings.get("language") or tts_settings.get("target_language") or ""
    ).strip()
    language = model_language(
        model,
        raw_language,
        endpoint,
    )
    if language:
        payload["language"] = language
    if family == "voxtral_tts":
        # Voxtral infers pronunciation from text; the preset selects the voice.
        payload.pop("language", None)

    compile_for_provider = get_performance_compiler()

    compiled = compile_for_provider(
        text, {**tts_settings, "xtts_model": model}, {**endpoint, "adapter": "audio_cpp"}
    )
    payload["input"] = compiled.input
    controls = getattr(compiled, "capabilities", {})
    transport = str(controls.get("instruction_transport") or "")
    if controls.get("requires_instruction") and not compiled.instructions.strip():
        raise ValueError("This audio.cpp model requires a voice description before synthesis.")
    if (
        is_design
        and not transport
        and not str(
            tts_settings.get("generation_prompt")
            or tts_settings.get("openai_audio_instructions")
            or ""
        ).strip()
    ):
        raise ValueError(
            "audio.cpp VoiceDesign models require instructions: provide a stable voice description in the general direction field."
        )
    if compiled.instructions and not transport:
        payload["instructions"] = compiled.instructions

    if reference_text and not is_prebuilt and not is_design and family_takes_reference_text(family):
        payload["reference_text"] = reference_text
    voice_ref = raw_voice_ref
    if not is_prebuilt and not is_design and isinstance(voice_ref, dict) and voice_ref:
        payload["voice_ref"] = dict(_forwardable_voice_reference(voice_ref, "voice_ref"))
        # A linked Pandrator ID identifies the local sample, not a voice cached
        # inside audio.cpp. VoxCPM rejects cached_voice_id even with audio present.
        payload.pop("voice", None)

    selected_options = selected_model_options(tts_settings, model, family)
    selected_options_authoritative = selected_options is not None
    if selected_options_authoritative:
        # A selected model map is the complete request-tuning source.  Legacy
        # scalar settings and raw option bags are intentionally ignored.
        options = selected_options
        # Voice auditions can request a fresh seed for one preview while the
        # persisted model map remains in the inherited settings snapshot.  The
        # preview boundary marks that explicit value with preview_service_id;
        # keep this one-shot request control authoritative for the audition.
        if (
            tts_settings.get("preview_service_id")
            and tts_settings.get("_preview_seed_explicit")
            and "audio_cpp_seed" in tts_settings
            and tts_settings.get("audio_cpp_seed") not in (None, "")
        ):
            preview_seed = tts_settings["audio_cpp_seed"]
            if isinstance(preview_seed, bool):
                raise ValueError("audio.cpp preview seed must be an integer.")
            try:
                parsed_preview_seed = int(preview_seed)
            except (TypeError, ValueError) as error:
                raise ValueError("audio.cpp preview seed must be an integer.") from error
            if isinstance(preview_seed, float) and not preview_seed.is_integer():
                raise ValueError("audio.cpp preview seed must be an integer.")
            if is_design:
                if not 0 <= parsed_preview_seed <= 0xFFFFFFFF:
                    raise ValueError("audio.cpp preview seed must be between 0 and 4294967295.")
                options["seed"] = parsed_preview_seed
            else:
                options["seed"] = validate_options(
                    family,
                    {"seed": parsed_preview_seed},
                )["seed"]
    else:
        raw_options = tts_settings.get("audio_cpp_options")
        if raw_options is None:
            raw_options = tts_settings.get("options")
        options = (
            _normalize_option_aliases(family, raw_options) if isinstance(raw_options, dict) else {}
        )
        if family == "xtts_v2":
            # XTTS conditions on the waveform alone, never its transcript.
            options.pop("reference_text", None)
        if family in _UNSUPPORTED_SPEED_FAMILIES:
            # Before the filter below: a legacy speed is refused, not dropped.
            _omit_neutral_speed(options, _UNSUPPORTED_SPEED_FAMILIES[family])
        if family == "ming3_tts" and not isinstance(options.get("speed"), str):
            _omit_neutral_speed(options, "Ming3 TTS")
        _reject_known_unsupported_options(family, model, options)
        options = _forwardable_legacy_options(family, model, options)
        if family in {"xtts_v2", "gradium_phonon", "ming3_tts", "ming3_audio"}:
            options = validate_options(family, options)
        for key in (
            "speed",
            "seed",
            "temperature",
            "top_k",
            "top_p",
            "max_tokens",
            "max_steps",
            "repetition_penalty",
            "guidance_scale",
            "num_inference_steps",
        ):
            value = tts_settings.get(f"audio_cpp_{key}")
            if value in (None, "") and key == "seed":
                value = tts_settings.get("seed")
            if value in (None, "") and key == "speed" and takes_common_speed(family):
                value = tts_settings.get("speed")
            if value not in (None, ""):
                if is_design and key == "seed":
                    if isinstance(value, bool):
                        raise ValueError("audio.cpp VoiceDesign seed must be an integer.")
                    try:
                        parsed_seed = int(value)
                    except (TypeError, ValueError) as error:
                        raise ValueError(
                            "audio.cpp VoiceDesign seed must be an integer."
                        ) from error
                    if isinstance(value, float) and not value.is_integer():
                        raise ValueError("audio.cpp VoiceDesign seed must be an integer.")
                    if not 0 <= parsed_seed <= 0xFFFFFFFF:
                        raise ValueError(
                            "audio.cpp VoiceDesign seed must be between 0 and 4294967295."
                        )
                    value = parsed_seed
                if family == "omnivoice" and key == "speed":
                    options[key] = value
                else:
                    payload[key] = (
                        str(value)
                        if key == "seed"
                        and isinstance(value, int)
                        and not isinstance(value, bool)
                        and value >= 2**53
                        else value
                    )

        _reject_known_unsupported_options(family, model, payload)

    if family == "ming3_tts":
        # The shared rate is numeric; options.speed is a native category.
        _omit_neutral_speed(payload, "Ming3 TTS")
        options["template_name"] = _ming3_tts_template(
            options, str(payload.get("voice") or ""), compiled.instructions
        )
        if "voice" in payload:
            options["voice_id"] = payload.pop("voice")

    if is_design:
        cloning_only_options = {
            "audio_sample",
            "clone",
            "cloning",
            "prompt_text",
            "ref_audio",
            "reference_audio",
            "reference_text",
            "speaker_wav",
            "voice_ref",
            "x_vector_only_mode",
        }
        options = {
            key: value
            for key, value in options.items()
            if str(key).strip().casefold() not in cloning_only_options
        }
    if not family_takes_reference_text(family):
        # A stale transcript in a raw option bag would be rejected as unknown.
        options.pop("reference_text", None)
    if family in {"magpie_tts", "neutts"} and voice and not is_design:
        # Magpie consumes its selected preset as an option, not OpenAI's
        # top-level voice field.  A selected voice is authoritative.
        options["voice_id"] = _magpie_voice_id(voice) if family == "magpie_tts" else voice
    if family == "pocket_tts" and reference_text and not is_design and not is_prebuilt:
        # Pocket's reviewed clone transcript is a request option.  It must win
        # over any stale value in a legacy raw option bag.
        options["voice_clone_text"] = reference_text
    if family in {"irodori_tts", "irodori_tts_v5", "moss_voicegen", "ming3_audio"} and language:
        options["language"] = payload.pop("language")
    if family == "moss_voicegen":
        native_seed = options.get("seed", payload.pop("seed", None))
        if native_seed is not None:
            # The native parser uses stoi, then casts to uint32_t. Preserve
            # all 32 seed bits using its accepted signed decimal spelling.
            numeric_seed = int(native_seed)
            if numeric_seed == 0xFFFFFFFF:
                raise ValueError(
                    "MOSS VoiceGen cannot use seed 4294967295: audio.cpp reads it "
                    "as -1, which means a random seed. Choose another seed."
                )
            options["seed"] = numeric_seed if numeric_seed < 2**31 else numeric_seed - 2**32
    if family == "cosyvoice3":
        options["template_name"] = "instruct" if compiled.instructions else "zero_shot"
    if family == "fireredtts3" and "instruct" in model.casefold():
        if linked_reference:
            options["template_name"] = "instruct_tts"
        else:
            if not compiled.instructions:
                raise ValueError(
                    "FireRedTTS3 Instruct without reference audio requires a voice description."
                )
            options["template_name"] = "voice_design"
    # A transcript saved the old way, in the options, counts as the transcript.
    effective_reference_text = reference_text or legacy_reference_text
    if (
        linked_reference
        and family == "omnivoice"
        and not effective_reference_text
        and not is_design
    ):
        raise ValueError(
            "OmniVoice linked voice references require a reviewed transcript."
            + _missing_transcript_remedy(tts_settings)
        )
    if family == "voxcpm2" and "ultimate_clone" in options:
        # A model-wide setting: it means nothing for a voice without a
        # recording, but a recording without its transcript is refused upstream.
        if not linked_reference or is_design:
            options.pop("ultimate_clone")
        elif _ultimate_clone_selected(options) and not effective_reference_text:
            raise ValueError(
                "VoxCPM2 ultimate cloning needs the exact transcript of the linked "
                "reference recording; add it to the voice or turn ultimate cloning off."
                + _missing_transcript_remedy(tts_settings)
            )
    if linked_reference and family == "qwen3_tts" and not is_design:
        options["x_vector_only_mode"] = not bool(effective_reference_text)
    # Compiler-owned transport safeguards take precedence over raw tuning.
    # In particular, Fish's generated bracket controls require tag-aware splits.
    options.update(compiled.request_options)
    if family in {"fish_audio_s2", "fish_audio"}:
        options.setdefault("text_chunk_size", FISH_AUDIO_TTS_TEXT_CHUNK_SIZE_DEFAULT)
    if family == "moss_ttsd" and linked_reference:
        option_reference_text = options.get("reference_text")
        if isinstance(option_reference_text, str) and option_reference_text.strip():
            normalized_reference_text = option_reference_text.strip()
            options["reference_text"] = (
                normalized_reference_text
                if normalized_reference_text.startswith("[S1]")
                else f"[S1] {normalized_reference_text}"
            )
    if transport in {"options.instruct", "options.instruction"}:
        for alias in ("instruct", "instruction", "instructions", "caption"):
            options.pop(alias, None)
            payload.pop(alias, None)
        if compiled.instructions:
            options[transport.split(".", 1)[1]] = compiled.instructions
    if model.casefold() in {
        "irodori_tts_500m_v3_f16",
        "irodori_tts_500m_v3_q8_0",
        "irodori_tts_600m_v3_voicedesign_f16",
        "irodori_tts_600m_v3_voicedesign_q8_0",
        "irodori_tts_v4_small_f16",
        "irodori_tts_v4_small_q8_0",
        "irodori_tts_v4_1_small_mf_f16",
        "irodori_tts_v4_1_small_mf_q8_0",
    }:
        options["no_ref"] = not linked_reference
    if family in _UNSUPPORTED_SPEED_FAMILIES:
        # Ordinary sessions inherit speed=1 even without any delivery direction.
        # Omit that no-op; reject an intentional unsupported speed locally.
        for request_fields in (payload, options):
            _omit_neutral_speed(request_fields, _UNSUPPORTED_SPEED_FAMILIES[family])
    if (
        family == "pocket_tts"
        and model.startswith("pocket_tts_french_")
        and "temperature" not in payload
    ):
        # Kyutai v3.3.0 uses .3; audio.cpp's sidecar-free French fallback is .7.
        options.setdefault("temperature", 0.3)
    if family == "kokoro_tts":
        configured = (endpoint.get("default_voices_by_language") or {}).get(model) or {}
        selected = (
            voice
            or str(options.get("voice_id") or "")
            or language_default_voice(configured, raw_language)
            or (endpoint.get("default_voices") or {}).get(model)
            or (endpoint.get("default_voice") if endpoint.get("default_model") == model else "")
            or preferred_preset_voice(family, raw_language)
            or "af_heart"
        )
        native_language = kokoro_voice_language(str(selected))
        if native_language:
            if language and language.split("-", 1)[0] != native_language.split("-", 1)[0]:
                raise ValueError("Choose a Kokoro voice matching the speech language.")
            # Generic English includes both accents; native `en` means only
            # American and fails for British voices. Use the selected accent.
            payload["language"] = native_language
        payload["voice"] = selected
        if "voice_id" in options:
            options["voice_id"] = selected
        if str(native_language or language or "en").startswith("en"):
            payload["input"] = prepare_english_for_espeak(str(payload["input"]))
    if family == "supertonic":
        payload["input"] = str(payload["input"]).translate(_SUPERTONIC_CHARACTERS)
    if family == "reverb":
        payload["input"] = spell_out_numbers(
            str(payload["input"]), str(language or voice or "en")[:2]
        )
    if model.casefold() == "kitten_tts_2_mini_f32":
        # Every TTS2 Mini voice speaks one language, and upstream refuses a
        # mismatched pair (500, "Kitten voice en.eleanor does not belong to
        # language de").
        configured = (endpoint.get("default_voices_by_language") or {}).get(model) or {}
        selected = str(
            voice
            or options.get("voice_id")
            or language_default_voice(configured, raw_language)
            or preferred_preset_voice(family, raw_language)
            or "en.eleanor"
        ).strip()
        prefix, dot, _ = selected.partition(".")
        if dot and language:
            spoken_base = prefix.casefold()
            text_base = language.split("-", 1)[0].casefold()
            if spoken_base != text_base:
                spoken = _LANGUAGES.get(spoken_base, prefix)
                written = _LANGUAGES.get(text_base, language)
                raise ValueError(
                    "Choose a KittenTTS voice for the speech language: "
                    f"{selected} speaks {spoken}, the text is {written}."
                )
        payload["voice"] = selected
        if "voice_id" in options:
            options["voice_id"] = selected
    if (
        family == "pocket_tts"
        and not is_design
        and not linked_reference
        and not payload.get("voice")
    ):
        # A PocketTTS session always needs a voice (0.9.7 answers 500
        # "PocketTTS session prepare() requires a session voice"). The Greek
        # package has one, Eleni.
        default_voice = AUDIO_CPP_MODEL_DEFAULT_VOICES.get(model)
        if default_voice:
            payload["voice"] = default_voice
            if "voice_id" in options:
                options["voice_id"] = default_voice
    if (
        family == "qwen3_tts"
        and is_prebuilt
        and not payload.get("voice")
        and not options.get("voice_id")
        and not options.get("speaker")
        and model in AUDIO_CPP_MODEL_DEFAULT_VOICES
    ):
        # Qwen CustomVoice speaks only as one of its own speakers.
        payload["voice"] = AUDIO_CPP_MODEL_DEFAULT_VOICES[model]
    validate_segment_text_window(model, payload["input"])
    options = single_segment_options(family, payload["input"], options)
    if family == "vibevoice":
        # VibeVoice reads only "Speaker N:" lines (0.9.6 answers 500 without
        # one) and drops any line without its own label, so the segment goes
        # as one line for its one speaker.
        payload["input"] = "Speaker 1: " + " ".join(str(payload["input"]).split())
    for key, value in options.items():
        if str(key).strip().casefold() in _VOICE_REFERENCE_OPTION_KEYS:
            _forwardable_voice_reference(value, f"option '{key}'")
    if options:
        payload["options"] = options
    return payload
