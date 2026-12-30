"""Local narration policies and one-segment audio.cpp request chunking.

Character targets are application policies, not model context limits. Native
chunk sizes and output-token budgets have different units and stay separate.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from .audio_cpp_inventory_data import family_metadata

REVIEWED_RUNTIME = "0.9.9"
NATIVE_SPLIT_ONLY_FAMILIES = frozenset({"f5_tts", "outetts"})
NATIVE_SPLIT_NOTE = (
    "audio.cpp may split each Pandrator segment again inside this model. "
    "Native sub-splits are not reported, so exact internal boundaries and pauses "
    "are not guaranteed. Pandrator's saved segments and recordings stay separate."
)
SINGLE_SEGMENT_SESSION_CHARACTERS = 65536

# XTTS's own tokenizer warns of truncated audio above these per-language
# character lengths (coqui-ai-TTS VoiceBpeTokenizer.char_limits).
XTTS_CHARACTER_LIMITS: dict[str, int] = {
    "en": 250,
    "de": 253,
    "fr": 273,
    "es": 239,
    "it": 213,
    "pt": 203,
    "pl": 224,
    "zh": 82,
    "ar": 166,
    "cs": 186,
    "ru": 182,
    "nl": 251,
    "tr": 226,
    "ja": 71,
    "hu": 224,
    "ko": 95,
    "hi": 150,
}
# Every other profile leaves a 10% reserve between its policy limit and its
# target. These languages are the ones whose reserve-adjusted XTTS limit is
# below the existing 200/230 budget; the other XTTS languages keep that budget.
XTTS_RESERVE_RATIO = 0.9
XTTS_LIMITED_LANGUAGES = frozenset({"ja", "zh", "ko", "ru", "ar", "hi"})


def xtts_language_base(language: str) -> str:
    base = str(language or "").strip().lower().replace("_", "-").split("-", 1)[0]
    return {"zh-cn": "zh", "zh-tw": "zh", "yue": "zh"}.get(base, base)


def xtts_reserved_limit(language: str) -> int | None:
    """XTTS's own character limit for a language less the shared 10% reserve."""
    base = xtts_language_base(language)
    if base not in XTTS_LIMITED_LANGUAGES:
        return None
    return math.floor(XTTS_CHARACTER_LIMITS[base] * XTTS_RESERVE_RATIO)


# These families' text_chunk_size defaults are Unicode character budgets.
# Confucius uses text tokens in its default mode; Pocket uses a separate
# tokenizer budget unless an explicit character-size override is supplied.
CHARACTER_CHUNK_FAMILIES = frozenset(
    {
        "audio8_tts",
        "breeze_tts",
        "chatterbox",
        "chatterbox_turbo",
        "cosyvoice3",
        "dots_tts",
        "echo_tts",
        "fireredtts3",
        "fish_audio",
        "fish_drama3",
        "gradium_phonon",
        "higgs_audio_tts",
        "inflect_v2",
        "kale_tts",
        "kitten_tts",
        "kitten_tts2",
        "kokoro_tts",
        "kugelaudio",
        "lfm2_audio",
        "lfm3_audio",
        "longcat_audiodit2",
        "m5_tts",
        "magpie_tts",
        "maya1",
        "ming3_audio",
        "ming3_tts",
        "moss_tts_local",
        "moss_tts_nano",
        "moss_tts_v15",
        "moss_voicegen",
        "neutts",
        "outetts",
        "piper_tts",
        "plapre",
        "qwen3_tts",
        "sanotts",
        "soprano_tts",
        "tiny_voca",
        "voxcpm1",
        "voxcpm2",
        "voxmel_tts",
        "voxtral_tts",
        "xtts_v2",
        "zipvoice",
        "zonos2",
        "zonos3",
    }
)


def _family(family: str) -> str:
    family = family.strip().lower()
    return {"fish_audio_s2": "fish_audio", "kokoro": "kokoro_tts"}.get(family, family)


def native_character_chunk_default(family: str) -> int | None:
    family = _family(family)
    if family not in CHARACTER_CHUNK_FAMILIES:
        return None
    metadata = family_metadata(family).get("options", {})
    for option in [*metadata.get("request", []), *metadata.get("session", [])]:
        value = option.get("default")
        if option.get("name") == "text_chunk_size" and type(value) is int and value > 0:
            return value
    return None


def narration_character_policy(family: str, language: str = "en") -> tuple[int, str]:
    """Return the family policy; Qwen and VoxCPM2 use direct conservative targets."""
    family = _family(family)
    if family == "xtts_v2":
        # _provider_profile applies the reserve for the direct XTTS runtime;
        # here the budget function applies it to this raw XTTS table limit.
        base = xtts_language_base(language)
        if base in XTTS_LIMITED_LANGUAGES:
            return XTTS_CHARACTER_LIMITS[base], f"audio.cpp xtts_v2 XTTS {base} character limit"
    # Cantonese is written in Chinese characters: the same speech per character.
    cjk = language.lower().replace("_", "-").split("-", 1)[0] in {"zh", "yue", "ja", "ko"}
    explicit = {
        "qwen3_tts": 350,
        "voxcpm1": 2000,
        "voxcpm2": 350,
        "breeze_tts": 500,
        "fish_audio": 300,
        "fireredtts3": 600,
        "magpie_tts": 100 if language.lower().startswith(("zh", "ko")) else 300,
        "moss_tts_nano": 256,
        # Native 128/380-character defaults select splitting, not input limits.
        # These narration policies keep ordinary passages together; Drama's
        # output/context budgets and Kitten's 1000-character ceiling still apply.
        "fish_drama3": 600,
        "kitten_tts2": 600,
        # 128 is a native splitting default, not a model input limit. These
        # ordinary narration policies stay above 160 after the shared reserve.
        "chatterbox": 200,
        "chatterbox_turbo": 200,
        "zipvoice": 200,
        "supertonic": 120 if language.lower().startswith(("ja", "ko")) else 300,
        "pocket_tts": 200,
        "confucius4_tts": 80 if cjk else 240,
        "irodori_tts": 80,
        "kokoro_tts": 100 if language.lower().startswith(("zh", "ja")) else 240,
        "gradium_phonon": 200,
        # kale-tts takes at most 510 phoneme symbols and 4096 prosody frames
        # per sentence. Its 400-character native chunk is a splitting default,
        # not a guarantee; 300 characters of English stay well inside it.
        "kale_tts": 300,
        # audio.cpp 0.9.9. Libra speaks at most 96 s, but slows down with length:
        # on an RX 480, 157 characters took 0.7 of their duration and 280 took
        # 1.6. Reverb splits its text after 30 s; 300 characters are about 20.
        "libra_tts": 200,
        "reverb": 300,
        "gigaedge_tts": 300,
        # The reference recording and the speech share a 60-second window.
        "longcat_audiodit2": 60 if cjk else 200,
        # 60 seconds and 1024 tokens per pass, four times what v4 takes.
        "irodori_tts_v5": 160,
        "ming3_tts": 50 if cjk else 300,
        "ming3_audio": 50 if cjk else 100,
        # Mistral recommends fewer than 300 words. The additional word budget
        # is enforced by Pandrator preparation, independently of characters.
        # Q8 Vulkan generation was checked progressively through ~1280 chars
        # on an 8 GiB GPU. The shared reserve keeps the default below that run.
        "voxtral_tts": 1280,
        # audio.cpp 0.9.6. Each segment is one request, so a model's output cap
        # per chunk bounds the segment: VoxMel 30 s, M5-TTS 500 frames at
        # 12.5 Hz (40 s), LFM3-Audio 512 frames of 80 ms (41 s), ZONOS2 2,000
        # frames at 86.13 Hz (23 s). On a 0.9.6 server 476 characters of
        # English came back whole from VoxMel, M5-TTS and LFM3-Audio as 21 to
        # 28 s of speech (17 to 23 characters a second). ZONOS2 was not run;
        # its target follows the same rate inside its shorter cap.
        "voxmel_tts": 300,
        "m5_tts": 300,
        "lfm3_audio": 300,
        "zonos2": 250,
        "pocket_tts_small": 200,
    }
    if cjk:
        # Output frames are not text tokens. Short frame budgets need smaller
        # CJK segments because each written character represents more speech.
        cjk_limits = {
            "voxcpm1": 500,
            "breeze_tts": 360,
            "higgs_audio_tts": 300,
            "moss_tts_local": 500,
            "moss_tts_nano": 50,
            "fireredtts3": 80,
            "fish_drama3": 300,
            # Korean Chatterbox has 384 speech tokens at 25 Hz: about 15 s.
            # A Latin-script character target cannot carry over to Hangul.
            "chatterbox": 70,
            # Written Chinese, Japanese and Korean run at about four to five
            # characters a second: the output caps above set these.
            "voxmel_tts": 100,
            "m5_tts": 120,
            "lfm3_audio": 120,
            "zonos2": 70,
            "libra_tts": 120,
        }
        if family in cjk_limits:
            return cjk_limits[family], f"audio.cpp {family} CJK output-budget policy"
    if family in explicit:
        return explicit[family], f"audio.cpp {family} application policy"
    native = native_character_chunk_default(family)
    if native is not None:
        return native, f"audio.cpp {family} reviewed native character budget"
    return 300, f"audio.cpp {family} conservative policy; no verified character ceiling"


def irodori_tokenizer_byte_bound(model: str, text: str) -> int:
    """Worst-case byte-fallback token count, including normalization and BOS."""
    normalized = text.replace(" ", "▁")
    prefix = 0 if "_v4_" in model else 3
    return len(normalized.encode("utf-8")) + prefix + 1


def validate_segment_text_window(model: str, text: str) -> None:
    # v5 reads four times the text of the earlier models.
    window = 1024 if model.startswith("irodori_tts_v5_") else 256
    if model.startswith("irodori_tts_") and irodori_tokenizer_byte_bound(model, text) > window:
        raise ValueError(
            f"Irodori speech text may exceed its {window}-token text window after normalization; "
            "split this segment in Pandrator before generation."
        )


def single_segment_options(family: str, text: str, options: Mapping[str, Any]) -> dict[str, Any]:
    """Keep a Pandrator speech segment whole where the native runtime allows it.

    This does not expand model context or output budgets. Model-specific hard
    limits remain in force. Native endline mode always splits at punctuation;
    Confucius' default mode and Pocket's omitted character size use token or
    sentence splitting. Explicit character budgets avoid those second passes.
    F5's reference-dependent splitting and OuteTTS's context/output retries
    cannot be disabled; they remain usable with the documented limitation.
    """
    family = _family(family)
    result = dict(options)
    if family == "soprano_tts" and len(text) > SINGLE_SEGMENT_SESSION_CHARACTERS:
        raise ValueError("Resegment this Soprano request in Pandrator before generation.")
    if family == "dramabox":
        # This controls entry to native long-form splitting, not output length.
        # The byte bound exceeds the speech estimator and all its nonverbal
        # regex contributions in the reviewed runtime. Keep explicit duration.
        scale = float(result.get("duration_scale") or 1.1)
        duration = float(result.get("duration_sec") or 0)
        threshold = max(86400.0, len(text.encode("utf-8")) * 100.0) * max(1.0, scale)
        threshold = max(threshold, duration)
        if not math.isfinite(threshold) or threshold > 3e38:
            raise ValueError("DramaBox duration settings exceed the single-segment request range.")
        result["audio_chunk_threshold_sec"] = threshold
    native = {
        item["name"]: item for item in family_metadata(family).get("options", {}).get("request", [])
    }
    if "text_chunk_size" not in native:
        return result
    supplied = result.get("text_chunk_size")
    if supplied is not None and (
        isinstance(supplied, bool) or not isinstance(supplied, int) or supplied <= 0
    ):
        raise ValueError("audio.cpp text_chunk_size must be a positive integer.")
    base = supplied if supplied is not None else native_character_chunk_default(family) or 0
    minimum = native["text_chunk_size"].get("min", 1)
    size = max(len(text), base, minimum, 1)
    maximum = native["text_chunk_size"].get("max")
    if maximum is not None and size > maximum:
        raise ValueError(
            f"The {family} speech segment exceeds its {maximum}-character chunk limit; "
            "resegment it in Pandrator before generation."
        )
    result["text_chunk_size"] = size
    mode = result.get(
        "text_chunk_mode",
        next(
            (
                item.get("default", "default")
                for item in native.values()
                if item.get("name") == "text_chunk_mode"
            ),
            "default",
        ),
    )
    if "text_chunk_mode" in native and (mode == "endline" or family == "confucius4_tts"):
        result["text_chunk_mode"] = "tag_aware"
    return result
