"""Descriptive preset identities, kept separate from synthesis language support.

Voxtral locale groups are preferences, not language gates. Qwen's speaker
profiles likewise describe native voices without restricting target languages.
Provider IDs and explicit saved names/defaults remain unchanged.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from copy import deepcopy
from functools import lru_cache
from typing import Any

from ..constants import (
    AUDIO_CPP_KOKORO_VOICES,
    KOKORO_PREFIX_LANGUAGE_CODES,
    KOKORO_VOICE_LANGUAGE_GROUPS,
)
from .audio_cpp_inventory_data import family_metadata, inventory

_AUDIO_CPP_SOURCE = (
    "https://github.com/0xShug0/audio.cpp/blob/488cdc6f4b2e16ce01f000c5d93e717e70c0ff76/docs/"
)
_LANGUAGES = {
    "ar": "Arabic",
    "da": "Danish",
    "de": "German",
    "el": "Greek",
    "en": "English",
    "es": "Spanish",
    "fi": "Finnish",
    "fr": "French",
    "hi": "Hindi",
    "it": "Italian",
    "ja": "Japanese",
    "ko": "Korean",
    "nl": "Dutch",
    "pl": "Polish",
    "pt": "Portuguese",
    "sv": "Swedish",
    "sw": "Swahili",
    "tr": "Turkish",
    "zh": "Chinese",
    "vi": "Vietnamese",
    "ru": "Russian",
}
# Descriptive evidence from the published Qwen CustomVoice speaker table.
# These are native profiles, not a restriction on synthesis language.
_QWEN = {
    "aiden": ("Aiden", "male", "en", "American", "Clear, sunny midrange", ("clear", "bright")),
    "ryan": ("Ryan", "male", "en", "", "Dynamic voice with a strong rhythmic drive", ()),
    "dylan": ("Dylan", "male", "zh", "Beijing", "Youthful, clear voice", ("clear",)),
    "eric": ("Eric", "male", "zh", "Sichuan", "Lively, slightly husky brightness", ("bright",)),
    "ono_anna": ("Ono Anna", "female", "ja", "", "Light, nimble and playful", ()),
    "serena": ("Serena", "female", "zh", "", "Warm and gentle", ("warm",)),
    "sohee": ("Sohee", "female", "ko", "", "Warm and expressive", ("warm",)),
    "uncle_fu": ("Uncle Fu", "male", "zh", "", "Low, mellow and seasoned", ("dark", "resonant")),
    "vivian": ("Vivian", "female", "zh", "", "Bright and slightly edgy", ("bright",)),
}


def qwen_speaker_profile(
    voice: str | None,
) -> tuple[str, str, str, str, list[str]] | None:
    """Return a Qwen speaker's documented gender, language, accent and tone."""
    entry = _QWEN.get(str(voice or "").lower())
    if entry is None:
        return None
    _name, gender, language, accent, description, textures = entry
    return gender, language, accent, description, list(textures)


_MAGPIE = {
    "EN-US": "en",
    "ES-US": "es",
    "FR-FR": "fr",
    "DE-DE": "de",
    "VI-VN": "vi",
    "IT-IT": "it",
    "ZH-CN": "zh",
    "HI-IN": "hi",
    "JA-JP": "ja",
}
# LFM3-Audio names each voice after its language: <language>_<gender>.
_LFM3_LANGUAGES = {
    "arabic": ("Arabic", "ar"),
    "danish": ("Danish", "da"),
    "german": ("German", "de"),
    "greek": ("Greek", "el"),
    "british_english": ("British English", "en-gb"),
    "american_english": ("American English", "en"),
    "finnish": ("Finnish", "fi"),
    "french": ("French", "fr"),
    "hebrew": ("Hebrew", "he"),
    "italian": ("Italian", "it"),
    "japanese": ("Japanese", "ja"),
    "korean": ("Korean", "ko"),
    "dutch": ("Dutch", "nl"),
    "polish": ("Polish", "pl"),
    "portuguese": ("Portuguese", "pt"),
    "spanish": ("Spanish", "es"),
    "swedish": ("Swedish", "sv"),
    "turkish": ("Turkish", "tr"),
    "chinese": ("Chinese", "zh"),
}
LFM3_AUDIO_VOICES = tuple(
    f"{region}_{gender}" for region in _LFM3_LANGUAGES for gender in ("female", "male")
)
_KITTEN_PRESETS = {
    str(voice).lower()
    for option in family_metadata("kitten_tts2").get("options", {}).get("request", [])
    if option.get("name") == "voice_id"
    for voice in option.get("values", [])
}
_POCKET_ENGLISH_PRESETS = {
    name.rsplit("/", 1)[-1].removesuffix(".safetensors")
    for package in inventory()["packages"]
    if package["id"] == "pocket_tts_english_safetensors"
    for name in package.get("files", [])
    if name.startswith("languages/english/embeddings/") and name.endswith(".safetensors")
}
_NEUTTS_PRESETS = {"dave", "emily", "greta", "jo", "juliette", "mateo", "paul", "sophie", "steven"}
CLASSIC_KITTEN_PRESETS = {
    "expr-voice-2-f": "Bella",
    "expr-voice-2-m": "Jasper",
    "expr-voice-3-f": "Luna",
    "expr-voice-3-m": "Bruno",
    "expr-voice-4-f": "Rosie",
    "expr-voice-4-m": "Hugo",
    "expr-voice-5-f": "Kiki",
    "expr-voice-5-m": "Leo",
}
_NAMED_COMPATIBLE_PRESETS = {
    "alloy",
    "ash",
    "ballad",
    "cedar",
    "coral",
    "echo",
    "fable",
    "marin",
    "nova",
    "onyx",
    "sage",
    "shimmer",
    "verse",
}


def _heard(male: str, female: str) -> dict[str, str]:
    return {**dict.fromkeys(male.split(), "male"), **dict.fromkeys(female.split(), "female")}


# Gender heard in recordings, for voices whose makers state none: a median pitch up
# to 140 Hz, or from 175 Hz (26 Dec 2026). What lies between, children's voices and
# names that say otherwise are left open. The documented voices come first.
MEASURED_VOICE_GENDER: dict[str, dict[str, str]] = {
    "kale_tts": _heard(
        male="earl jack magnus owen toby",
        female="kenzie",
    ),
    "kitten_tts": _heard(
        male="""
            da.mads da.rasmus de.felix de.jonas de.otis de.vincent en.danny en.max en.otis
            en.vincent es.diego es.javier es.otis es.vincent fi.juho fi.ville fr.antoine
            fr.julien fr.louis hi.arjun it.luca it.marco it.otis it.vincent ko.jihoon
            nl.bram pt.otis pt.rafael pt.thiago pt.vincent ru.dmitri ru.ivan ru.otis
            ru.vincent sv.oskar sw.baraka sw.juma
        """,
        female="""
            da.freja de.diana de.eleanor de.grace de.iris de.serena en.diana en.eleanor
            en.grace en.iris en.serena es.carmen es.diana es.eleanor es.grace es.iris
            es.lucia es.serena fi.aino fi.helmi fr.camille fr.chloe fr.manon hi.ananya
            hi.priya it.chiara it.diana it.eleanor it.giulia it.grace it.iris it.serena
            ko.seoyeon nl.fenna nl.sanne pt.beatriz pt.camila pt.diana pt.eleanor pt.grace
            pt.iris pt.serena ru.anastasia ru.diana ru.eleanor ru.grace ru.iris ru.natasha
            ru.serena sv.astrid sw.neema sw.zawadi tr.elif tr.zeynep
        """,
    ),
    "kitten_tts2": _heard(
        male="""
            Alfred ArabicFalconer ArabicNews Bruno CalmHostageNegotiator ChineseNewsCctv
            ChineseXianxiaMaster Dante DutchGrandpaStory Elliot FairytaleNarratorWhimsical
            Frank FrenchDocumentary FrenchWaiter German GermanKneipe GriefEulogy Herbert
            HindiBollywoodDrama HindiYogaTeacher Italian ItalianGondolier ItalianOperaTenor
            Julian KoreanKdramaConfession Marcus Matthew NervousFirstDate Otis
            PolishMountainGuide PolishNewsAnchor Portuguese PortugueseFado
            PortugueseNewsAnchor PreparedBruno Reginald Russian RussianFairyTale
            RussianSpaceControl RussianTaxiDriver SarcasticCoworker SpanishTango
            TurkishFisherman Victor Vincent Walter
        """,
        female="""
            AirportAnnouncer ArabicMother Bella Chinese ChineseLivestreamSeller Diana
            Dolores DutchBaker DutchWeatherPresenter Edith Eleanor FrenchTeacher
            GermanTrainAnnouncement Grace Hindi HindiCollegeFriends IndonesianNewsAnchor
            IndonesianTourGuide ItalianFashionDesigner ItalianNonnaKitchen
            JapaneseAnimeHeroine JapaneseGrandma Kiki KoreanNewsAnchor Luna Maeve
            NewsAnchorFemale PolishBabciaPierogi PolishPoetryStudent PortugueseBeach Rosie
            RussianBabushka RussianLiteratureTeacher Sable Saoirse Serena SpanishAbuela
            SpanishBreakupSad SpanishNews TurkishGrandmaCooking TurkishNewsAnchor Victoria
            WeatherPresenterCheerful Willow
        """,
    ),
    "libra_tts": _heard(
        male="bob jon omar sam",
        female="",
    ),
}


@lru_cache(maxsize=None)
def _package_language(model: str) -> str:
    """The one language a package speaks, or "" when it speaks none or many."""
    from .audio_cpp_catalogue import package_metadata

    languages = package_metadata(model).get("supported_languages") or []
    return str(languages[0]) if len(languages) == 1 else ""


def language_default_voice(defaults: Mapping[str, Any], language: str) -> str | None:
    """Prefer an exact locale, then its base language, preserving saved IDs."""
    normalized = language.strip().replace("_", "-").lower()
    values = {str(key).replace("_", "-").lower(): value for key, value in defaults.items()}
    for key in (normalized, normalized.split("-", 1)[0]):
        if key in values and isinstance(values[key], str):
            return values[key]
    if normalized and "-" not in normalized:
        for key, value in values.items():
            if key.split("-", 1)[0] == normalized and isinstance(value, str):
                return value
    return None


def kokoro_voice_language(voice: str) -> str | None:
    """Native Kokoro phonemizer language, including a blend's shared accent."""
    codes = {
        "a": "en-us",
        "b": "en-gb",
        "e": "es",
        "f": "fr",
        "h": "hi",
        "i": "it",
        "j": "ja",
        "p": "pt",
        "z": "zh",
    }
    found = set()
    for part in voice.split("+"):
        match = re.fullmatch(
            r"([abefhijpz])[fm]_[a-z0-9_]+(?:\(\s*\d+(?:\.\d+)?\s*\))?", part.strip(), re.IGNORECASE
        )
        if not match:
            return None
        found.add(codes[match[1].lower()])
    return next(iter(found)) if len(found) == 1 else None


def _info(
    name: str,
    gender: str = "",
    language: str = "",
    *,
    multilingual: bool = False,
    label: str = "",
    accent: str = "",
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "display_name": name,
        "gender": gender,
        "language_code": language,
        "multilingual": multilingual,
        "pandrator_preset": True,
        "language_label": label or _LANGUAGES.get(language, language) or "Multilingual",
    }
    if accent:
        result["accent"] = accent
    if language and not multilingual:
        result["supported_languages"] = [language]
    return result


def preset_voice_info(family: str, model: str, voice: str) -> dict[str, Any]:
    """Return sourced preset metadata, or nothing for an unknown identity."""
    info = _documented_voice_info(family, model, voice)
    if info.get("gender"):
        return info
    measured = {
        name.lower(): gender for name, gender in MEASURED_VOICE_GENDER.get(family, {}).items()
    }.get(voice.lower())
    if not measured:
        return info
    if not info:
        info = _info(voice, label="Voice language not documented")
    return {**info, "gender": measured}


def _documented_voice_info(family: str, model: str, voice: str) -> dict[str, Any]:
    key = voice.lower()
    if family == "gradium_phonon" and key == "default":
        language = _package_language(model)
        return _info("Default", language=language, multilingual=not language)
    if family in {"ming3_tts", "ming3_audio"}:
        if voice.startswith(("US_", "UK_")):
            return _info(
                voice.split("_", 1)[1],
                language="en",
                accent="American" if voice.startswith("US_") else "British",
            )
        if family == "ming3_audio":
            return _info(voice, label="Voice language not documented")
    if family == "voxtral_tts":
        if key in {
            "casual_female",
            "casual_male",
            "cheerful_female",
            "neutral_female",
            "neutral_male",
        }:
            style, gender = key.split("_")
            return _info(f"{style.title()} · {gender.title()}", gender, multilingual=True)
        match = re.fullmatch(r"(ar|de|es|fr|hi|it|nl|pt)_(female|male)", key)
        if match and key != "ar_female":
            language, gender = match.groups()
            return _info(
                f"{_LANGUAGES[language]} · {gender.title()}",
                gender,
                language,
                multilingual=True,
                label=f"{_LANGUAGES[language]} preset · Multilingual",
            )
    if family == "qwen3_tts" and key in _QWEN:
        name, gender, language, accent, _description, _textures = _QWEN[key]
        label = f"Native language: {_LANGUAGES[language]}"
        if accent:
            label = f"Native accent: {accent} {_LANGUAGES[language]}"
        return _info(name, gender, language, multilingual=True, label=label, accent=accent)
    if family == "kokoro_tts":
        match = re.fullmatch(r"([abdefhijpz])([fm])_(.+)", key)
        if match and key in AUDIO_CPP_KOKORO_VOICES:
            prefix, gender, name = match.groups()
            return _info(
                name.replace("_", " ").title(),
                "female" if gender == "f" else "male",
                "en-us" if prefix == "a" else KOKORO_PREFIX_LANGUAGE_CODES[prefix],
                label={"p": "Brazilian Portuguese", "z": "Mandarin Chinese"}.get(
                    prefix, KOKORO_VOICE_LANGUAGE_GROUPS[prefix]
                ),
                accent={"a": "American", "b": "British", "p": "Brazilian"}.get(prefix, ""),
            )
    if family == "pocket_tts" and (key in _POCKET_ENGLISH_PRESETS or key == "eleni"):
        # A built-in voice speaks the language of the package that reads it.
        language = _package_language(model)
        if language:
            return _info(voice.replace("_", " ").title(), language=language)
    if family == "libra_tts":
        return _info(voice.title(), multilingual=True)
    if family == "reverb":
        match = re.fullmatch(r"(de|en|es|fr|it|pl|pt)_(female|male)_(.+)", key)
        if match:
            language, gender, style = match.groups()
            return _info(
                f"{style.replace('_', ' ').capitalize()} · {gender.title()}",
                gender,
                language,
                multilingual=True,
                label=f"{_LANGUAGES[language]} preset · Multilingual",
            )
    if family == "gigaedge_tts" and key in {"voice_1", "voice_2"}:
        gender = "female" if key == "voice_1" else "male"
        return _info(f"Voice {key[-1]} · {gender.title()}", gender, "ru")
    if family == "kale_tts":
        # Ten English designed voices; upstream publishes no gender for them.
        return _info(
            voice.title(),
            language="en",
            accent="British" if key in {"amy", "jack"} else "American",
        )
    if family == "kitten_tts" and model == "kitten_tts_mini_0_8_orig":
        name = CLASSIC_KITTEN_PRESETS.get(key) or next(
            (name for name in CLASSIC_KITTEN_PRESETS.values() if name.lower() == key),
            None,
        )
        if name:
            return _info(name, language="en")
    if family == "kitten_tts" and model == "kitten_tts_2_mini_f32":
        match = re.fullmatch(r"([a-z]{2})\.(.+)", key)
        if match:
            language, name = match.groups()
            return _info(name.title(), language=language)
    if family == "kitten_tts2" and key in _KITTEN_PRESETS:
        language_presets = {
            "arabic": "ar",
            "chinese": "zh",
            "french": "fr",
            "german": "de",
            "hindi": "hi",
            "italian": "it",
            "portuguese": "pt",
            "russian": "ru",
            "spanish": "es",
            "dutch": "nl",
            "indonesian": "id",
            "japanese": "ja",
            "korean": "ko",
            "polish": "pl",
            "turkish": "tr",
        }
        if key == "preparedbruno":
            return _info("Prepared Bruno", label="Language not documented")
        language = next(
            (code for name, code in language_presets.items() if key.startswith(name)), "en"
        )
        return _info(voice, language=language)
    if family == "kugelaudio":
        if key in {"default", "clear"}:
            return _info(
                "German · Female" + (" · Clear" if key == "clear" else ""),
                "female",
                "de",
                multilingual=True,
                label="Native language: German",
            )
        if key in {"english_female", "english_male"}:
            gender = key.split("_")[1]
            return _info(
                f"British English · {gender.title()}",
                gender,
                "en-gb",
                multilingual=True,
                label="Native accent: British English",
                accent="British",
            )
    if family == "pocket_tts_small" and key == "alba":
        return _info("Alba", language="en")
    if family == "tiny_voca" and key in {"m2", "f2"}:
        gender = "male" if key == "m2" else "female"
        return _info(f"{gender.title()} ({voice})", gender, "en")
    if family == "lfm3_audio":
        match = re.fullmatch(r"([a-z_]+)_(female|male)", key)
        if match and match.group(1) in _LFM3_LANGUAGES:
            label, language = _LFM3_LANGUAGES[match.group(1)]
            gender = match.group(2)
            return _info(f"{label} · {gender.title()}", gender, language, label=label)
    if family == "m5_tts" and "customvoice" in model and key == "1":
        return _info("Speaker 1", label="Voice language not documented")
    if family == "neutts" and key in _NEUTTS_PRESETS:
        return _info(voice.title(), label="Voice language not documented")
    if family == "supertonic" and re.fullmatch(r"[fm][1-5]", key):
        gender = "female" if key[0] == "f" else "male"
        return _info(f"{gender.title()} {key[1]}", gender, multilingual=True)
    if family == "lfm2_audio" and key in {"us_male", "us_female", "uk_male", "uk_female"}:
        region, gender = key.split("_")
        label = "American English" if region == "us" else "British English"
        return _info(
            f"{label} · {gender.title()}", gender, "en" if region == "us" else "en-gb", label=label
        )
    if family == "magpie_tts":
        parts = voice.split(".")
        if len(parts) >= 3 and parts[0] == "Magpie-Multilingual" and parts[1] in _MAGPIE:
            speaker = parts[2]
            if speaker in {"Sofia", "Aria", "Jason", "Leo", "John Van Stan"}:
                gender = "female" if speaker in {"Sofia", "Aria"} else "male"
                result = _info(
                    speaker + (f" · {parts[3]}" if len(parts) > 3 else ""),
                    gender,
                    _MAGPIE[parts[1]],
                )
                result["locale"] = parts[1].lower()
                return result
    return {}


def _family(service: Mapping[str, Any], model: Mapping[str, Any]) -> str:
    declared = str(model.get("family") or "")
    if declared:
        return declared
    identifier = str(service.get("profile_id") or service.get("id") or "").lower()
    if identifier in {
        "voxtral",
        "pandrator-voxtral-fastapi",
        "voxtral-second-state",
        "voxtral-vllm-omni",
    }:
        return "voxtral_tts"
    if identifier in {"kokoro", "kokoro-remsky"}:
        return "kokoro_tts"
    if identifier in {"kobold_qwen", "qwen3-second-state", "pandrator-kobold-qwen-fastapi"}:
        return "qwen3_tts"
    if identifier == "magpie":
        return "magpie_tts"
    return ""


def _preferred(family: str) -> dict[str, str]:
    if family == "gradium_phonon":
        return {"en": "default"}
    if family == "ming3_tts":
        return {"en": "US_Emma"}
    if family == "ming3_audio":
        return {"en": "US_James", "zh": "灵小柔"}
    if family == "voxtral_tts":
        return {
            "en": "casual_male",
            **{lang: f"{lang}_male" for lang in ("ar", "de", "es", "fr", "hi", "it", "nl", "pt")},
        }
    if family == "qwen3_tts":
        return {"en": "Aiden", "zh": "Serena", "ja": "Ono_Anna", "ko": "Sohee"}
    if family == "kokoro_tts":
        return {
            "en": "af_heart",
            "en-gb": "bf_emma",
            "es": "ef_dora",
            "fr": "ff_siwis",
            "hi": "hf_alpha",
            "it": "if_sara",
            "ja": "jf_alpha",
            "pt": "pf_dora",
            "zh": "zf_xiaobei",
        }
    if family == "lfm2_audio":
        return {"en": "us_male", "en-us": "us_male", "en-gb": "uk_male"}
    if family == "magpie_tts":
        return {
            language: f"Magpie-Multilingual.{locale}.Sofia" for locale, language in _MAGPIE.items()
        }
    if family == "kitten_tts2":
        return {
            "en": "Bruno",
            "ja": "JapaneseTrainConductor",
            "ko": "KoreanNewsAnchor",
            "pl": "PolishNewsAnchor",
            "nl": "DutchWeatherPresenter",
            "id": "IndonesianNewsAnchor",
            "tr": "TurkishNewsAnchor",
            **{
                code: name.title()
                for code, name in _LANGUAGES.items()
                if code in {"ar", "zh", "fr", "de", "hi", "it", "pt", "ru", "es"}
            },
        }
    if family == "kugelaudio":
        return {"de": "default", "en": "english_female", "en-gb": "english_female"}
    if family == "lfm3_audio":
        return {language: f"{region}_female" for region, (_, language) in _LFM3_LANGUAGES.items()}
    if family == "tiny_voca":
        return {"en": "M2"}
    if family == "reverb":
        # A voice speaks all seven languages, most naturally its own.
        return {
            "en": "en_female_narrator",
            "de": "de_female_standard",
            "es": "es_male_standard_1",
            "fr": "fr_female_standard",
            "it": "it_male_standard",
            "pl": "pl_male_standard",
            "pt": "pt_female_standard",
        }
    if family == "kale_tts":
        return {"en": "kenzie", "en-us": "kenzie", "en-gb": "amy"}
    if family == "kitten_tts":
        # KittenTTS 2 Mini's voices are language-qualified; the first voice of
        # each curated language follows upstream's own example for English.
        from .audio_cpp_catalogue import curation

        voices = (curation().get("models") or {}).get("kitten_tts_2_mini_f32", {}).get(
            "preset_voices"
        ) or []
        preferred = {"en": "en.eleanor"}
        for voice in voices:
            language = str(voice).split(".", 1)[0]
            preferred.setdefault(language, str(voice))
        return preferred
    if family == "pocket_tts":
        return {"el": "eleni"}
    return {}


def preferred_preset_voice(family: str, language: str) -> str | None:
    return language_default_voice(_preferred(family), language)


def decorate_preset_voices(service: dict[str, Any], *, include_defaults: bool = True) -> None:
    """Enrich only advertised presets; retain saved metadata and chosen defaults."""
    model_rows = service.get("model_catalog") or []
    rows = {str(row["id"]): row for row in model_rows if isinstance(row, dict) and row.get("id")}
    catalogues = service.get("voice_catalogues") or {}
    metadata = deepcopy(service.get("voice_metadata") or {})
    defaults = deepcopy(service.get("default_voices_by_language") or {})
    model_ids = list(
        dict.fromkeys(str(model) for model in [*(service.get("models") or []), *catalogues, *rows])
    )
    for model in model_ids:
        row = rows.get(model, {"id": model})
        mode = row.get("voice_mode") or (service.get("model_voice_modes") or {}).get(model)
        if (
            mode in {"cloning", "design", "optional_cloning"}
            or str(model).lower() == "voice cloning"
        ):
            continue
        family = _family(service, row)
        voices = catalogues.get(model)
        if voices is None:
            voices = (
                service.get("voices") or []
                if not catalogues or model == service.get("default_model")
                else []
            )
        if not isinstance(voices, list):
            continue
        available = {str(voice).lower(): str(voice) for voice in voices if isinstance(voice, str)}
        for voice in available.values():
            info: dict[str, Any] = preset_voice_info(family, model, voice)
            if not info and voice.lower() in _NAMED_COMPATIBLE_PRESETS:
                # Formatting an ID establishes no language or gender facts.
                info = {"display_name": voice.title()}
            if not info:
                continue
            folder = "community_models/" if family == "libra_tts" else "models/"
            source = _AUDIO_CPP_SOURCE + folder + family + ".md"
            info.update(id=voice, model=model)
            if info.get("pandrator_preset"):
                info["source_url"] = source
            extra_sources = {
                "kokoro_tts": "https://huggingface.co/hexgrad/Kokoro-82M/blob/main/VOICES.md",
                "qwen3_tts": "https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice",
                "supertonic": "https://supertone-inc.github.io/supertonic-py/voices/",
                "kitten_tts": "https://huggingface.co/KittenML/kitten-tts-mini-0.8/blob/main/config.json",
                "kale_tts": "https://huggingface.co/KaleComputer/kale-tts-1-nano",
            }
            if info.get("pandrator_preset"):
                info["sources"] = [
                    source,
                    *([extra_sources[family]] if family in extra_sources else []),
                ]
            old = metadata.get(f"{model}:{voice}") or metadata.get(voice) or {}
            old = old if isinstance(old, dict) else {}
            merged = {
                **info,
                **{key: value for key, value in old.items() if value is not None and value != ""},
            }
            if not old.get("display_name") or old.get("display_name") == voice:
                merged["display_name"] = (
                    old.get("name")
                    if old.get("name") and old["name"] != voice
                    else info["display_name"]
                )
            metadata[f"{model}:{voice}"] = merged
        preferred = {
            language: available[voice.lower()]
            for language, voice in _preferred(family).items()
            if voice.lower() in available
        }
        # A family not listed here compares with its own preferred English voice.
        standard = {
            "voxtral_tts": "casual_male",
            "qwen3_tts": "Aiden",
            "kokoro_tts": "af_heart",
            "lfm2_audio": "us_male",
            "magpie_tts": "Magpie-Multilingual.EN-US.Sofia",
            "kitten_tts2": "Bruno",
            "kugelaudio": "default",
            "lfm3_audio": "american_english_female",
            "tiny_voca": "M2",
            # Families with several packages: this only matters for the
            # packages whose voice list holds the named voice.
            "kale_tts": "kenzie",
            "kitten_tts": "en.eleanor",
            "pocket_tts": "eleni",
            "reverb": "en_female_narrator",
        }.get(family) or _preferred(family).get("en", "")
        selected = str((service.get("default_voices") or {}).get(model) or "")
        if not selected and model == service.get("default_model"):
            selected = str(service.get("default_voice") or "")
        if selected and selected.lower() != standard.lower():
            preferred = {}
        if include_defaults and preferred:
            defaults[model] = {**preferred, **(defaults.get(model) or {})}
    if metadata:
        service["voice_metadata"] = metadata
    if defaults:
        service["default_voices_by_language"] = defaults
