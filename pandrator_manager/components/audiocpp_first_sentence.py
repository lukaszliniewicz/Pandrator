"""Language, sentence and voice choices for audio.cpp's first test sentence."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .audiocpp import MODEL_PACKAGES

SPEECH_CHECK_SENTENCES: dict[str, str] = {
    "en": "Hello! This is your new voice.",
    "pl": "Dzień dobry! To jest twój nowy głos.",
    "de": "Hallo! Das ist deine neue Stimme.",
    "fr": "Bonjour ! Voici votre nouvelle voix.",
    "es": "¡Hola! Esta es tu nueva voz.",
    "it": "Ciao! Questa è la tua nuova voce.",
    "pt": "Olá! Esta é a sua nova voz.",
    "ru": "Здравствуйте! Это ваш новый голос.",
    "uk": "Вітаю! Це ваш новий голос.",
    "ja": "こんにちは！これがあなたの新しい声です。",
    "zh": "你好！这是你的新声音。",
    "ko": "안녕하세요! 이것은 당신의 새 목소리입니다.",
    "hi": "नमस्ते! यह आपकी नई आवाज़ है।",
    "nl": "Hallo! Dit is je nieuwe stem.",
    "tr": "Merhaba! Bu sizin yeni sesiniz.",
    "ar": "مرحبا! هذا صوتك الجديد.",
    "vi": "Xin chào! Đây là giọng nói mới của bạn.",
    "id": "Halo! Ini suara baru Anda.",
    "cs": "Dobrý den! Toto je váš nový hlas.",
    "sv": "Hej! Det här är din nya röst.",
    "da": "Hej! Dette er din nye stemme.",
    "no": "Hei! Dette er din nye stemme.",
    "fi": "Hei! Tämä on uusi äänesi.",
    "el": "Γεια σας! Αυτή είναι η νέα σας φωνή.",
    "he": "שלום! זה הקול החדש שלך.",
    "hu": "Helló! Ez az új hangod.",
    "ro": "Bună! Aceasta este noua ta voce.",
    "bg": "Здравейте! Това е новият ви глас.",
    "sk": "Dobrý deň! Toto je váš nový hlas.",
    "sl": "Pozdravljeni! To je vaš novi glas.",
    "hr": "Bok! Ovo je tvoj novi glas.",
    "et": "Tere! See on sinu uus hääl.",
    "lv": "Sveiki! Šī ir jūsu jaunā balss.",
    "lt": "Sveiki! Tai jūsų naujasis balsas.",
    "th": "สวัสดี! นี่คือเสียงใหม่ของคุณ",
}

_QWEN_LANGUAGE_NAMES = {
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
_FIRERED_LANGUAGE_NAMES = {
    **_QWEN_LANGUAGE_NAMES,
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


def _base_language(value: object) -> str:
    return str(value or "").strip().lower().replace("_", "-").split("-", 1)[0]


def supported_languages(model_info: Mapping[str, Any]) -> list[str]:
    value = model_info.get("supported_languages")
    if not isinstance(value, list):
        support = model_info.get("language_support")
        value = support.get("languages") if isinstance(support, Mapping) else None
    if not isinstance(value, list):
        return []
    return [
        str(item)
        for item in value
        if isinstance(item, str) and item.strip()
    ]


def has_ready_voice(model_info: Mapping[str, Any]) -> bool:
    return str(model_info.get("voice_mode") or "").strip().lower() in {
        "prebuilt",
        "hybrid",
    }


def speech_check_language(
    model_info: Mapping[str, Any],
    preferred: str,
) -> tuple[str, str, str]:
    """Pick a language, its sentence and the tag the model understands.

    The person's language is used when the model speaks it; otherwise the
    first language the model has.  Languages without a sentence in the table
    fall back to the first the model supports that has one, else English.
    """

    languages = supported_languages(model_info)
    preferred_tag = str(preferred or "").strip().lower().replace("_", "-")
    preferred_base = _base_language(preferred_tag)
    chosen: str | None = None
    if preferred_tag:
        for tag in languages:
            if tag.lower() == preferred_tag or _base_language(tag) == preferred_base:
                chosen = tag
                break
    if chosen is None and languages:
        chosen = languages[0]
    if chosen is None:
        chosen = "en"
    base = _base_language(chosen)
    text = SPEECH_CHECK_SENTENCES.get(base)
    if text is None:
        for tag in languages:
            candidate = _base_language(tag)
            if candidate in SPEECH_CHECK_SENTENCES:
                chosen = tag
                base = candidate
                text = SPEECH_CHECK_SENTENCES[candidate]
                break
    if text is None:
        chosen = "en"
        base = "en"
        text = SPEECH_CHECK_SENTENCES["en"]
    return base, text, chosen


def speech_check_request_language(family: str, chosen_tag: str) -> str:
    family = str(family or "").strip().lower()
    base = _base_language(chosen_tag)
    if family == "qwen3_tts":
        return _QWEN_LANGUAGE_NAMES.get(base, "English")
    if family == "fireredtts3":
        return _FIRERED_LANGUAGE_NAMES.get(base, "English")
    if family in {
        "pocket_tts",
        "fish_audio",
        "fish_audio_s2",
        "fish_drama3",
        "voxcpm2",
        "breeze_tts",
        "cosyvoice3",
    }:
        return ""
    if family == "magpie_tts":
        return {
            "ar-ae": "ar-AE",
            "ar-sa": "ar-SA",
            "pt-br": "pt-BR",
        }.get(str(chosen_tag).lower(), base)
    if family == "kokoro_tts":
        return str(chosen_tag).lower()
    return base or str(chosen_tag)


def _family_voice_option(family: str) -> Mapping[str, Any] | None:
    try:
        from ..audio_cpp_inventory import inventory

        families = inventory().get("families")
    except Exception:
        return None
    if not isinstance(families, list):
        return None
    row = next(
        (
            item
            for item in families
            if isinstance(item, dict) and item.get("id") == family
        ),
        None,
    )
    options = ((row or {}).get("options") or {}).get("request")
    if not isinstance(options, list):
        return None
    return next(
        (
            option
            for option in options
            if isinstance(option, dict)
            and option.get("name") in {"voice_id", "voice", "speaker"}
        ),
        None,
    )


def speech_check_voice(
    model_id: str,
    model_info: Mapping[str, Any],
    language: str,
) -> str:
    family = str(model_info.get("family") or "").strip().lower()
    base = _base_language(language)
    if family == "kokoro_tts":
        return {
            "en": "af_heart",
            "es": "ef_dora",
            "fr": "ff_siwis",
            "hi": "hf_alpha",
            "it": "if_sara",
            "ja": "jf_alpha",
            "pt": "pf_dora",
            "zh": "zf_xiaobei",
        }.get(base, "af_heart")
    if family == "qwen3_tts" and "customvoice" in model_id:
        return "Aiden"
    if family == "magpie_tts":
        return "Aria"
    if family == "supertonic":
        return "M1"
    if family == "pocket_tts":
        package = MODEL_PACKAGES.get(model_id)
        if package is not None:
            for name in package.files:
                if "embeddings/" in name and name.endswith(".safetensors"):
                    return Path(name).stem
            if "pocket_tts_english" in model_id:
                return "alba"
        return ""
    option = _family_voice_option(family)
    if option is not None:
        default = option.get("default")
        if isinstance(default, str) and default:
            return default
        values = option.get("values")
        if isinstance(values, list) and values:
            return str(values[0])
    return ""
