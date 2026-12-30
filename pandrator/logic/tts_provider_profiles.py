import copy
import json
from pathlib import Path

from ..constants import AUDIO_CPP_KOKORO_VOICES, magpie_voice_catalog
from .audio_cpp_catalogue import family_metadata, speech_model_catalog
from .audio_cpp_inventory_data import inventory
from .audio_cpp_parameters import request_parameters_for_model
from .audio_cpp_segmentation import narration_character_policy
from .preset_voice_metadata import (
    CLASSIC_KITTEN_PRESETS,
    LFM3_AUDIO_VOICES,
    decorate_preset_voices,
)

OPENAI_ADAPTER = "openai_compatible"
AUDIO_CPP_ADAPTER = "audio_cpp"
GENERIC_JSON_ADAPTER = "generic_json"
ELEVENLABS_NATIVE_ADAPTER = "elevenlabs_native"
AZURE_SPEECH_ADAPTER = "azure_speech"

# audio.cpp v0.7.2 ships these model families.  The server remains the source
# of truth when it advertises a live catalogue; these entries keep a fresh or
# offline first-class service useful before its catalogue has been refreshed.
AUDIO_CPP_MODEL_CATALOG = [
    {
        "id": "qwen3_tts_1_7b_base_q8_0",
        "family": "qwen3_tts",
        "voice_mode": "cloning",
    },
    {
        "id": "qwen3_tts_1_7b_customvoice_q8_0",
        "family": "qwen3_tts",
        "voice_mode": "prebuilt",
    },
    {
        "id": "qwen3_tts_1_7b_voicedesign_q8_0",
        "family": "qwen3_tts",
        "voice_mode": "design",
        "supported_languages": [
            "zh",
            "en",
            "ja",
            "ko",
            "de",
            "fr",
            "ru",
            "pt",
            "es",
            "it",
        ],
        "license": {
            "name": "Apache-2.0",
            "url": "https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign",
        },
    },
    {
        "id": "fish_audio_s2_pro_q8_0",
        "family": "fish_audio_s2",
        "voice_mode": "cloning",
    },
    {
        "id": "voxcpm2_q8_0",
        "family": "voxcpm2",
        "voice_mode": "cloning",
    },
    {
        "id": "magpie_tts_q8_0",
        "family": "magpie_tts",
        "voice_mode": "prebuilt",
    },
    {
        "id": "chatterbox_q8_0",
        "family": "chatterbox",
        "voice_mode": "cloning",
    },
    {
        "id": "omnivoice_q8_0",
        "family": "omnivoice",
        "voice_mode": "cloning",
    },
    {
        "id": "pocket_tts_english_q8_0",
        "family": "pocket_tts",
        "voice_mode": "hybrid",
    },
    {
        "id": "fireredtts3_base_q8_0",
        "family": "fireredtts3",
        "voice_mode": "cloning",
        "experimental": True,
    },
    {
        "id": "breeze_tts_2_q8_0",
        "family": "breeze_tts",
        # Breeze can synthesize from instructions alone or use a linked
        # reference recording and transcript for voice cloning.
        "voice_mode": "optional_cloning",
        "license": {
            "name": "BreezeBlue Research and Non-Commercial License 1.1",
            "url": (
                "https://huggingface.co/audio-cpp/audio.cpp-gguf/blob/"
                "dc6fecccc2b0c6bdda0a8b2f38fa61394fee0b9c/"
                "Breeze-TTS-2-GGUF/LICENSE"
            ),
        },
        "usage_note": (
            "Research and non-commercial use only; commercial use requires "
            "a separate written licence."
        ),
    },
]


# Live server IDs still own selectability. This versioned inventory supplies
# metadata even for speech packages that have not been installed yet.
_audio_cpp_existing = {item["id"]: item for item in AUDIO_CPP_MODEL_CATALOG}
for _metadata in speech_model_catalog():
    _model = _audio_cpp_existing.get(_metadata["id"])
    if _model is None:
        _model = {}
        AUDIO_CPP_MODEL_CATALOG.append(_model)
    _model.update(_metadata)
    _model["catalogue_info"] = copy.deepcopy(_metadata)
    if _model["family"] == "fish_audio":
        _model["family"] = "fish_audio_s2"

for _audio_cpp_model in AUDIO_CPP_MODEL_CATALOG:
    _family = str(_audio_cpp_model["family"])
    _policy_limit = narration_character_policy(_family)[0]
    _audio_cpp_model["recommended_chunk_characters"] = (
        _policy_limit if _family == "qwen3_tts" else _policy_limit * 9 // 10
    )
    _audio_cpp_model["request_parameters"] = request_parameters_for_model(
        str(_audio_cpp_model.get("family") or ""), str(_audio_cpp_model["id"])
    )

AUDIO_CPP_VOICE_DESIGN_MODELS = tuple(
    item["id"]
    for item in AUDIO_CPP_MODEL_CATALOG
    if item.get("pandrator_features", {}).get("voice_design") == "documented"
)

AUDIO_CPP_MODEL_VOICE_MODES = {item["id"]: item["voice_mode"] for item in AUDIO_CPP_MODEL_CATALOG}
AUDIO_CPP_PREBUILT_VOICES = [
    "Aiden",
    "Dylan",
    "Eric",
    "Ono_Anna",
    "Ryan",
    "Serena",
    "Sohee",
    "Uncle_Fu",
    "Vivian",
    *magpie_voice_catalog(),
    "alba",
]


def _audio_cpp_model_preset(model: dict) -> list[str] | None:
    model_id = str(model.get("id") or "")
    family = str(model.get("family") or "")
    if str(model.get("voice_mode") or "") not in {"prebuilt", "hybrid"}:
        return None
    if isinstance(model.get("preset_voices"), list):
        return list(model["preset_voices"])
    if family == "gradium_phonon":
        return ["default"]
    if family == "kokoro_tts":
        return list(AUDIO_CPP_KOKORO_VOICES)
    if family == "qwen3_tts" and "customvoice" in model_id:
        return list(AUDIO_CPP_PREBUILT_VOICES[:9])
    if family == "magpie_tts":
        return magpie_voice_catalog()
    if family == "kitten_tts":
        # 0.9.7's family spec lists both Mini 0.8's classic names and the
        # language-qualified TTS2 voices; only Mini 0.8 uses the classic set.
        return list(CLASSIC_KITTEN_PRESETS) if model_id == "kitten_tts_mini_0_8_orig" else None
    if family == "pocket_tts" and "pocket_tts_english_" in model_id:
        if model_id.endswith("_safetensors"):
            package = next((row for row in inventory()["packages"] if row["id"] == model_id), {})
            return [
                Path(name).stem
                for name in package.get("files", [])
                if name.startswith("languages/english/embeddings/")
                and name.endswith(".safetensors")
            ]
        return ["alba"]
    if family == "pocket_tts" and "pocket_tts_french_" in model_id:
        return ["cosette"]
    if family == "supertonic":
        return [f"{gender}{number}" for gender in ("F", "M") for number in range(1, 6)]
    if family == "lfm2_audio":
        return [] if "_jp_" in model_id else ["us_male", "us_female", "uk_male", "uk_female"]
    if family == "lfm3_audio":
        return list(LFM3_AUDIO_VOICES)
    if family == "pocket_tts_small":
        return ["alba"]
    if family in {
        "kitten_tts2",
        "kugelaudio",
        "m5_tts",
        "neutts",
        "plapre",
        "tiny_voca",
        "voxtral_tts",
        "ming3_tts",
        "ming3_audio",
        "libra_tts",
        "reverb",
        "gigaedge_tts",
    }:
        options = family_metadata(family).get("options", {}).get("request", [])
        return next(
            (
                list(option.get("values", []))
                for option in options
                if option.get("name") == "voice_id"
            ),
            [],
        )
    return None


AUDIO_CPP_MODEL_PRESETS: dict[str, list[str]] = {}
for _audio_cpp_model in AUDIO_CPP_MODEL_CATALOG:
    _audio_cpp_presets = _audio_cpp_model_preset(_audio_cpp_model)
    if _audio_cpp_presets is not None:
        AUDIO_CPP_MODEL_PRESETS[str(_audio_cpp_model["id"])] = _audio_cpp_presets

AUDIO_CPP_MODEL_DEFAULT_VOICES: dict[str, str] = {}
for _audio_cpp_model in AUDIO_CPP_MODEL_CATALOG:
    _audio_cpp_model_id = str(_audio_cpp_model["id"])
    _audio_cpp_model_presets = AUDIO_CPP_MODEL_PRESETS.get(_audio_cpp_model_id, [])
    if not _audio_cpp_model_presets:
        continue
    _audio_cpp_default_voice = _audio_cpp_model_presets[0]
    _native_voice_default = next(
        (
            option.get("default")
            for option in family_metadata(str(_audio_cpp_model.get("family") or ""))
            .get("options", {})
            .get("request", [])
            if option.get("name") == "voice_id"
        ),
        None,
    )
    if isinstance(_native_voice_default, str):
        _audio_cpp_default_voice = next(
            (
                voice
                for voice in _audio_cpp_model_presets
                if voice.lower() == _native_voice_default.lower()
            ),
            _audio_cpp_default_voice,
        )
    if str(_audio_cpp_model.get("family") or "") == "kokoro_tts":
        _audio_cpp_default_voice = "af_heart"
    elif str(_audio_cpp_model.get("family") or "") == "voxtral_tts":
        _audio_cpp_default_voice = "casual_male"
    elif str(_audio_cpp_model.get("family") or "") == "lfm3_audio":
        _audio_cpp_default_voice = "american_english_female"
    elif _audio_cpp_model_id == "kitten_tts_mini_0_8_orig":
        # 0.9.7's spec dropped the classic default; this is what its server
        # picks with no voice (Leo).
        _audio_cpp_default_voice = "expr-voice-5-m"
    elif _audio_cpp_model_id == "kitten_tts_2_mini_f32":
        # Upstream's own example voice for the language-qualified voices.
        _audio_cpp_default_voice = "en.eleanor"
    elif (
        str(_audio_cpp_model.get("family") or "") == "qwen3_tts"
        and "customvoice" in _audio_cpp_model_id
    ):
        _audio_cpp_default_voice = "Aiden"
    AUDIO_CPP_MODEL_DEFAULT_VOICES[_audio_cpp_model_id] = _audio_cpp_default_voice


_AZURE_MAI_VOICE_CATALOGUE_PATH = Path(__file__).with_name("azure_mai_voice_catalogue.json")
with _AZURE_MAI_VOICE_CATALOGUE_PATH.open(encoding="utf-8") as _azure_catalogue_file:
    _AZURE_MAI_VOICE_CATALOGUE = json.load(_azure_catalogue_file)

AZURE_SPEECH_MODELS = list(_AZURE_MAI_VOICE_CATALOGUE["models"])
AZURE_SPEECH_DEFAULT_MODEL = "MAI-Voice-2.1"
AZURE_SPEECH_DEFAULT_VOICE = "en-US-Ethan:MAI-Voice-2.1"
AZURE_SPEECH_DEFAULT_FLASH_VOICE = "en-US-Ethan:MAI-Voice-2.1-Flash"
AZURE_SPEECH_OUTPUT_FORMAT = "audio-24khz-160kbitrate-mono-mp3"
AZURE_SPEECH_SOURCE_URL = _AZURE_MAI_VOICE_CATALOGUE["source_url"]
AZURE_SPEECH_LEGACY_MODEL_ALIASES = {
    "MAI-Voice-2": "MAI-Voice-2.1",
    "MAI-Voice-2-Flash": "MAI-Voice-2.1-Flash",
}

_AZURE_MAI_VOICE_ROWS = _AZURE_MAI_VOICE_CATALOGUE["rows"]
AZURE_SPEECH_VOICE_CATALOGUES = {
    model: [
        f"{row['voice_id']}:{model}"
        for row in _AZURE_MAI_VOICE_ROWS
        if model in row["supported_models"]
    ]
    for model in AZURE_SPEECH_MODELS
}
AZURE_SPEECH_VOICES = [
    voice for model in AZURE_SPEECH_MODELS for voice in AZURE_SPEECH_VOICE_CATALOGUES[model]
]
AZURE_SPEECH_VOICE_METADATA = {
    f"{model}:{voice_id}": {
        "id": voice_id,
        "voice_id": voice_id,
        "model": model,
        "locale": row["locale"],
        "language": row["language"],
        "gender": row["gender"],
        "styles": list(row["supported_styles"]),
        "source": AZURE_SPEECH_SOURCE_URL,
        "checked_at": _AZURE_MAI_VOICE_CATALOGUE["checked_at"],
    }
    for model in AZURE_SPEECH_MODELS
    for row in _AZURE_MAI_VOICE_ROWS
    if model in row["supported_models"]
    for voice_id in [f"{row['voice_id']}:{model}"]
}


def _openai_profile(
    profile_id: str,
    name: str,
    api_base: str,
    source_url: str,
    models: list[str],
    voices: list[str] | None = None,
    voices_path: str = "",
    notes: str = "",
    auth_mode: str = "bearer",
    speech_path: str = "/v1/audio/speech",
    supports_prebuilt_voices: bool = True,
    models_are_manual: bool = False,
    credential_required: bool = False,
) -> dict:
    return {
        "id": profile_id,
        "name": name,
        "description": "OpenAI-compatible JSON speech API.",
        "source_url": source_url,
        "api_base": api_base,
        "provider": "openai",
        "adapter": OPENAI_ADAPTER,
        "speech_path": speech_path,
        "models_path": "/v1/models",
        "voices_path": voices_path,
        "request_fields": {
            "text": "input",
            "model": "model",
            "voice": "voice",
            "speed": "speed",
            "format": "response_format",
        },
        "request_defaults": {},
        "models": models,
        "voices": voices or [],
        "supports_prebuilt_voices": supports_prebuilt_voices,
        "auth_mode": auth_mode,
        "models_are_manual": models_are_manual,
        "credential_required": credential_required,
        "notes": notes,
    }


def _audio_cpp_profile() -> dict:
    """Return the opt-in profile for an externally managed audio.cpp server."""

    model_catalog = copy.deepcopy(AUDIO_CPP_MODEL_CATALOG)
    model_ids = [str(item["id"]) for item in model_catalog]

    return {
        "id": "audio-cpp-experimental",
        "profile_id": "audio-cpp-experimental",
        "name": "External audio.cpp endpoint",
        "description": (
            "Externally managed audio.cpp server with live model and model-specific "
            "voice discovery. The legacy profile ID remains compatible."
        ),
        "source_url": "https://github.com/0xShug0/audio.cpp",
        "api_base": "http://127.0.0.1:8080",
        "provider": "openai",
        "adapter": AUDIO_CPP_ADAPTER,
        "speech_path": "/v1/audio/speech",
        "models_path": "/v1/models",
        "voices_path": "/v1/audio/voices",
        "request_fields": {
            "text": "input",
            "model": "model",
            "voice": "voice",
            "speed": "",
            "format": "response_format",
        },
        "request_defaults": {},
        "models": model_ids,
        "model_catalog": model_catalog,
        "model_voice_modes": copy.deepcopy(AUDIO_CPP_MODEL_VOICE_MODES),
        "generation_prompt_models": list(AUDIO_CPP_VOICE_DESIGN_MODELS),
        # audio.cpp voice names are model-specific. Keep the provider-wide
        # fallback empty so Qwen, Magpie, and Pocket presets never leak into
        # cloning-only models when the live catalogue is unavailable.
        "voices": [],
        "voice_catalogues": copy.deepcopy(AUDIO_CPP_MODEL_PRESETS),
        "default_voices": copy.deepcopy(AUDIO_CPP_MODEL_DEFAULT_VOICES),
        "supports_prebuilt_voices": True,
        "supports_voice_cloning": True,
        "supports_voice_deletion": False,
        "voice_reference_text": "optional",
        "auth_mode": "none",
        "models_are_manual": False,
        "credential_required": False,
        "notes": (
            "Start audiocpp_server with its JSON config, then refresh the TTS "
            "catalogue. Configure audio.cpp voice presets or voice_dir (including "
            "prompt_text where a model needs a reference transcript). Pandrator "
            "links Voice Library references locally; it does not upload or delete "
            "server voices."
        ),
    }


def _generic_profile(
    profile_id: str,
    name: str,
    api_base: str,
    source_url: str,
    speech_path: str,
    request_fields: dict[str, str],
    request_defaults: dict | None = None,
    models: list[str] | None = None,
    voices: list[str] | None = None,
    supports_prebuilt_voices: bool = False,
    notes: str = "",
    credential_required: bool = False,
) -> dict:
    return {
        "id": profile_id,
        "name": name,
        "description": "Known JSON speech API mapping.",
        "source_url": source_url,
        "api_base": api_base,
        "provider": "openai",
        "adapter": GENERIC_JSON_ADAPTER,
        "speech_path": speech_path,
        "models_path": "",
        "voices_path": "",
        "request_fields": {
            key: str(request_fields.get(key) or "")
            for key in ("text", "model", "voice", "speed", "format")
        },
        "request_defaults": request_defaults or {},
        "models": models or [],
        "voices": voices or [],
        "supports_prebuilt_voices": supports_prebuilt_voices,
        "credential_required": credential_required,
        "notes": notes,
    }


def _elevenlabs_profile() -> dict:
    return {
        "id": "elevenlabs",
        "profile_id": "elevenlabs-native",
        "name": "ElevenLabs (native API)",
        "description": (
            "Native ElevenLabs text-to-speech API. This is not an OpenAI-compatible endpoint; "
            "it requires an ElevenLabs API key."
        ),
        "source_url": "https://elevenlabs.io/docs/api-reference/text-to-speech",
        "api_base": "https://api.elevenlabs.io",
        "provider": "elevenlabs",
        "adapter": ELEVENLABS_NATIVE_ADAPTER,
        "speech_path": "/v1/text-to-speech/{voice_id}",
        "models_path": "/v1/models",
        "voices_path": "/v2/voices",
        "request_fields": {
            "text": "text",
            "model": "model_id",
            "voice": "voice_id",
            "speed": "",
            "format": "",
        },
        "request_defaults": {"output_format": "mp3_44100_128"},
        "models": [
            "eleven_v4",
            "eleven_v4_turbo",
            "eleven_v3",
            "eleven_multilingual_v2",
            "eleven_flash_v2_5",
            "eleven_turbo_v2_5",
        ],
        "generation_prompt_models": ["eleven_v4", "eleven_v4_turbo", "eleven_v3"],
        "voices": [],
        "supports_prebuilt_voices": True,
        "auth_mode": "xi-api-key",
        "credential_required": True,
        "notes": (
            "Eleven v4 uses the native dialogue API; v4 Turbo uses its realtime WebSocket route. "
            "Older models use the native text-to-speech route. Refresh models and voices from "
            "ElevenLabs' official catalogue endpoints. Voice cloning and library access depend on your account."
        ),
    }


def _azure_speech_profile() -> dict:
    model_labels = {
        "MAI-Voice-2.1": "MAI Voice 2.1",
        "MAI-Voice-2.1-Flash": "MAI Voice 2.1 Flash",
    }
    model_catalog = [
        {
            "id": model,
            "name": model_labels[model],
            "unit": "characters",
            "source": "Azure pricing",
            "source_url": AZURE_SPEECH_SOURCE_URL,
        }
        for model in AZURE_SPEECH_MODELS
    ]
    return {
        "id": "azure-speech-mai-voice-2",
        "profile_id": "azure-speech-mai-voice-2",
        "name": "Azure Speech · MAI Voice 2.1",
        "description": ("Native Azure Speech SSML endpoint for the prebuilt MAI Voice 2.1 models."),
        "source_url": AZURE_SPEECH_SOURCE_URL,
        "api_base": "https://YOUR-REGION.tts.speech.microsoft.com",
        "provider": "azure",
        "adapter": AZURE_SPEECH_ADAPTER,
        "speech_path": "/cognitiveservices/v1",
        "models_path": "",
        "voices_path": "",
        "request_fields": {
            "text": "ssml",
            "model": "",
            "voice": "",
            "speed": "",
            "format": "",
        },
        "request_defaults": {"output_format": AZURE_SPEECH_OUTPUT_FORMAT},
        "settings": {
            "azure_speech_style": "",
            "azure_speech_style_degree": 1.0,
            "azure_speech_output_format": AZURE_SPEECH_OUTPUT_FORMAT,
        },
        "models": list(AZURE_SPEECH_MODELS),
        "default_model": AZURE_SPEECH_DEFAULT_MODEL,
        "voices": list(AZURE_SPEECH_VOICES),
        "default_voice": AZURE_SPEECH_DEFAULT_VOICE,
        "voice_catalogues": {
            model: list(voices) for model, voices in AZURE_SPEECH_VOICE_CATALOGUES.items()
        },
        "default_voices": {
            AZURE_SPEECH_MODELS[0]: AZURE_SPEECH_DEFAULT_VOICE,
            AZURE_SPEECH_MODELS[1]: AZURE_SPEECH_DEFAULT_FLASH_VOICE,
        },
        "voice_metadata": copy.deepcopy(AZURE_SPEECH_VOICE_METADATA),
        "model_catalog": model_catalog,
        "generation_prompt_models": [],
        "pricing": {
            model: {"unit": "characters", "source": "Azure pricing"}
            for model in AZURE_SPEECH_MODELS
        },
        "supports_prebuilt_voices": True,
        "auth_mode": "subscription-key",
        "credential_required": True,
        "api_key_env": "AZURE_SPEECH_KEY",
        "notes": (
            "Static prebuilt voice catalogue copied from Microsoft's MAI-Voice docs. "
            "MAI-Voice-2 resolves to MAI-Voice-2.1 and MAI-Voice-2-Flash resolves "
            "to MAI-Voice-2.1-Flash at request time. This profile intentionally "
            "excludes gated instant voice cloning."
        ),
    }


_VOXTRAL_RUST_VOICES = [
    "casual_female",
    "casual_male",
    "cheerful_female",
    "neutral_female",
    "neutral_male",
    "fr_male",
    "fr_female",
    "es_male",
    "es_female",
    "de_male",
    "de_female",
    "pt_male",
    "pt_female",
    "it_male",
    "it_female",
    "nl_male",
    "nl_female",
    "ar_male",
    "hi_male",
    "hi_female",
]


TTS_PROVIDER_PROFILES = [
    _audio_cpp_profile(),
    _elevenlabs_profile(),
    _azure_speech_profile(),
    _openai_profile(
        "azure-openai-v1",
        "Azure OpenAI (v1 TTS)",
        "https://YOUR-RESOURCE.openai.azure.com",
        "https://learn.microsoft.com/azure/foundry/openai/reference-preview-latest?view=foundry-classic",
        [],
        [],
        notes="Enter your Azure resource URL and add each deployed TTS model/deployment name manually.",
        auth_mode="api-key",
        speech_path="/openai/v1/audio/speech?api-version=preview",
        supports_prebuilt_voices=False,
        models_are_manual=True,
        credential_required=True,
    ),
    _openai_profile(
        "pandrator-xtts2-api",
        "XTTS v2 - lukaszliniewicz/xtts2_api",
        "http://127.0.0.1:8020",
        "https://github.com/lukaszliniewicz/xtts2_api",
        ["tts_models/multilingual/multi-dataset/xtts_v2"],
        voices_path="/v1/files",
        notes="Alternate custom connection to Pandrator's installer-supported XTTS2 API. Discover Models/Voices lists uploaded voice file IDs.",
    ),
    _openai_profile(
        "pandrator-voxcpm-fastapi",
        "VoxCPM2 - lukaszliniewicz/voxcpm_fastapi",
        "http://127.0.0.1:8020",
        "https://github.com/lukaszliniewicz/voxcpm_fastapi",
        ["openbmb/VoxCPM2", "voxcpm2"],
        ["default"],
        notes="Alternate custom connection to Pandrator's installer-supported VoxCPM2 server.",
    ),
    _openai_profile(
        "pandrator-fishs2-fastapi",
        "FishS2 - lukaszliniewicz/fishs2-cpp-fastapi",
        "http://127.0.0.1:8020",
        "https://github.com/lukaszliniewicz/fishs2-cpp-fastapi",
        ["fishaudio/s2-pro", "fishs2", "fish-s2", "s2-pro"],
        ["default"],
        notes="Alternate custom connection to Pandrator's installer-supported FishS2 server.",
    ),
    _openai_profile(
        "pandrator-voxtral-fastapi",
        "Voxtral - lukaszliniewicz/voxtral-fastapi",
        "http://127.0.0.1:8000",
        "https://github.com/lukaszliniewicz/voxtral-fastapi",
        ["auto", "gguf", "bf16"],
        ["casual_female"],
        voices_path="/v1/audio/voices",
        notes="Alternate custom connection to Pandrator's installer-supported Voxtral server.",
    ),
    _openai_profile(
        "pandrator-chatterbox-fastapi",
        "Chatterbox - lukaszliniewicz/chatterbox-fastapi",
        "http://127.0.0.1:8040",
        "https://github.com/lukaszliniewicz/chatterbox-fastapi",
        ["chatterbox-turbo", "chatterbox-multilingual", "chatterbox-en"],
        voices_path="/v1/files",
        notes="Alternate custom connection to Pandrator's installer-supported Chatterbox server.",
    ),
    _openai_profile(
        "pandrator-kobold-qwen-fastapi",
        "Qwen3-TTS - lukaszliniewicz/kobold-qwen-fastapi",
        "http://127.0.0.1:8042",
        "https://github.com/lukaszliniewicz/kobold-qwen-fastapi",
        ["qwen3-tts"],
        ["kobo"],
        voices_path="/v1/audio/voices",
        notes="Alternate custom connection to Pandrator's installer-supported Qwen3-TTS KoboldCpp wrapper.",
    ),
    _openai_profile(
        "chatterbox-travisvn",
        "Chatterbox - travisvn/chatterbox-tts-api",
        "http://127.0.0.1:4123",
        "https://github.com/travisvn/chatterbox-tts-api",
        ["chatterbox-tts-1"],
        ["alloy"],
        voices_path="/voices",
        notes="Default port is 4123. The wrapper also offers multipart voice-library management outside this profile.",
    ),
    _openai_profile(
        "chatterbox-brioch",
        "Chatterbox - Brioch/chatterbox-tts-api",
        "http://127.0.0.1:5001",
        "https://github.com/Brioch/chatterbox-tts-api",
        ["Chatterbox", "Chatterbox-Multilingual", "Chatterbox-Turbo"],
        notes="Voice names correspond to reference files mounted into the wrapper's voices directory.",
    ),
    _openai_profile(
        "voxtral-second-state",
        "Voxtral - second-state/voxtral_tts_rs",
        "http://127.0.0.1:8080",
        "https://github.com/second-state/voxtral_tts_rs",
        ["voxtral-4b-tts"],
        _VOXTRAL_RUST_VOICES,
        notes="Uses non-streaming requests because Pandrator expects a complete audio response.",
    ),
    _openai_profile(
        "voxtral-vllm-omni",
        "Voxtral - vLLM-Omni server",
        "http://127.0.0.1:8091",
        "https://github.com/vllm-project/vllm-omni",
        ["mistralai/Voxtral-4B-TTS-2603"],
        ["casual_female", "casual_male"],
        notes="The official Voxtral launch example uses port 8091; adjust it to match your launch command.",
    ),
    _openai_profile(
        "cosyvoice-jianchang512",
        "CosyVoice - jianchang512/cosyvoice-api",
        "http://127.0.0.1:9233",
        "https://github.com/jianchang512/cosyvoice-api",
        ["tts-1"],
        [
            "\u4e2d\u6587\u5973",
            "\u4e2d\u6587\u7537",
            "\u65e5\u8bed\u7537",
            "\u7ca4\u8bed\u5973",
            "\u82f1\u6587\u5973",
            "\u82f1\u6587\u7537",
            "\u97e9\u8bed\u5973",
        ],
        notes="The wrapper's current OpenAI-compatible endpoint defaults to port 9233.",
    ),
    _generic_profile(
        "matcha-projecte-aina",
        "Matcha-TTS - projecte-aina/tts-api",
        "http://127.0.0.1:8000",
        "https://github.com/projecte-aina/tts-api",
        "/api/tts",
        {"text": "text", "voice": "voice"},
        {"type": "text", "language": "ca-es"},
        models=["matcha-tts"],
        voices=["quim", "ona", "lluc"],
        supports_prebuilt_voices=True,
        notes="The default language is ca-es; change the server/profile mapping if another deployed model requires it.",
    ),
    _generic_profile(
        "styletts2-salad",
        "StyleTTS2 - SaladTechnologies/styletts2-api",
        "http://127.0.0.1:4321",
        "https://github.com/SaladTechnologies/styletts2-api",
        "/generate",
        {"text": "text"},
        models=["styletts2"],
        notes="The upstream REST contract documents a text-only POST /generate request.",
    ),
    _generic_profile(
        "fish-speech-official",
        "Fish Speech - fishaudio/fish-speech API server",
        "http://127.0.0.1:8080",
        "https://github.com/fishaudio/fish-speech",
        "/v1/tts",
        {"text": "text", "voice": "reference_id", "format": "format"},
        {"normalize": True, "latency": "normal"},
        models=["fish-speech"],
        supports_prebuilt_voices=True,
        notes="The voice value is sent as reference_id. Inline reference audio/text payloads are not configured by this profile.",
    ),
    _openai_profile(
        "open-unified-tts",
        "Open Unified TTS - loserbcc/open-unified-tts",
        "http://127.0.0.1:8765",
        "https://github.com/loserbcc/open-unified-tts",
        ["tts-1"],
        ["bf_emma", "am_adam"],
        voices_path="/v1/voices",
        notes="The active backend and available voices are configured inside Open Unified TTS.",
    ),
    _openai_profile(
        "qwen3-second-state",
        "Qwen3-TTS - second-state/qwen3_audio_api",
        "http://127.0.0.1:8000",
        "https://github.com/second-state/qwen3_audio_api",
        ["qwen3-tts"],
        ["Vivian", "Ryan", "Serena"],
        notes="This profile covers preset voices. Reference-audio cloning fields require additional configuration.",
    ),
    _openai_profile(
        "kokoro-remsky",
        "Kokoro - remsky/Kokoro-FastAPI",
        "http://127.0.0.1:8880",
        "https://github.com/remsky/Kokoro-FastAPI",
        ["kokoro"],
        ["af_heart", "af_bella", "af_sky", "am_adam", "bf_emma"],
        voices_path="/v1/audio/voices",
        notes="This is an alternate custom connection to Kokoro-FastAPI, separate from Pandrator's first-class Kokoro service.",
    ),
    _generic_profile(
        "piper-native-http",
        "Piper - native piper.http_server",
        "http://127.0.0.1:5000",
        "https://github.com/OHF-Voice/piper1-gpl",
        "/",
        {"text": "text"},
        models=["piper"],
        notes="The native server uses its configured model and accepts JSON containing text at POST /.",
    ),
    _openai_profile(
        "piper-kamil-krawiec",
        "Piper - Kamil-Krawiec/piper-tts-http-server",
        "http://127.0.0.1:5000",
        "https://github.com/Kamil-Krawiec/piper-tts-http-server",
        ["piper"],
        notes="Voice names use Piper identifiers such as en_US-lessac-medium and are downloaded on demand.",
    ),
]


for _preset_profile in TTS_PROVIDER_PROFILES:
    decorate_preset_voices(_preset_profile, include_defaults=False)


def list_tts_provider_profiles() -> list[dict]:
    return copy.deepcopy(TTS_PROVIDER_PROFILES)


def get_tts_provider_profile(profile_id: str) -> dict | None:
    normalized_id = str(profile_id or "").strip()
    for profile in TTS_PROVIDER_PROFILES:
        if profile["id"] == normalized_id:
            return copy.deepcopy(profile)
    return None
