"""audio.cpp 0.9.9's new speech models: what is offered and what is sent.

Tried on a real 0.9.9 server on 25 December 2026 (Vulkan, RX 480) through
Pandrator's own request builder, each result read back by Whisper. Libra spoke
fifteen of its sixteen languages (Punjabi was not tried), Reverb all seven and
cloned a German voice into English and Polish. It read "1984" as "YN84" until
numbers went out as words. Chotu answered 500 "Chotu currently supports the CPU
backend only", and Chatterbox 500 "Japanese text with kanji needs the Japanese
dictionary".
"""

from __future__ import annotations

import pytest

from pandrator.logic import tts_handler
from pandrator.logic.audio_cpp_catalogue import package_metadata
from pandrator.logic.audio_cpp_parameters import validate_model_options
from pandrator.logic.audio_cpp_segmentation import (
    narration_character_policy,
    validate_segment_text_window,
)
from pandrator.logic.tts_provider_profiles import AUDIO_CPP_MODEL_PRESETS
from pandrator_manager.components.audiocpp import MODEL_PACKAGES

LIBRA = "libra_tts_q8_0"
REVERB = "reverb_tts_q8_0"
GIGAEDGE = "gigaedge_tts_f16"
IRODORI = "irodori_tts_v5_small_mf_q8_0"
LONGCAT = "longcat_audiodit2_nar_3_5b_dmdr_q8_0"
RECORDING = {"type": "base64", "data": "data:audio/wav;base64,UklGRg=="}


def _request(model: str, text: str = "Some text.", **settings):
    return tts_handler._build_audio_cpp_audio_payload(text, {"model": model, **settings}, {})


@pytest.mark.parametrize("model", [LIBRA, REVERB, GIGAEDGE, IRODORI, LONGCAT])
def test_new_models_can_be_installed(model):
    assert model in MODEL_PACKAGES


@pytest.mark.parametrize("language", ["pl", "nl", "ja", "multilingual"])
def test_phonon_40m_speaks_with_its_one_voice(language):
    model = f"gradium_phonon_40m_{language}_q8_0"
    assert model in MODEL_PACKAGES
    assert AUDIO_CPP_MODEL_PRESETS[model] == ["default"]
    assert package_metadata(model)["license"]["commercial_use"] == "noncommercial"


@pytest.mark.parametrize("model", ["chotu_tts_v0_3_f32", "yue2_rs_ftw_4_6b_q8_0"])
def test_models_held_back_are_not_offered(model):
    assert model not in MODEL_PACKAGES


def test_chatterbox_speaks_chinese_but_is_not_offered_for_japanese():
    languages = package_metadata("chatterbox_q8_0")["supported_languages"]
    assert "zh" in languages
    assert "ja" not in languages


@pytest.mark.parametrize(
    ("model", "voice", "count"),
    [(LIBRA, "nina", 8), (REVERB, "pl_male_standard", None), (GIGAEDGE, "voice_1", 2)],
)
def test_ready_made_voices_are_listed(model, voice, count):
    voices = AUDIO_CPP_MODEL_PRESETS[model]
    assert voice in voices
    assert count is None or len(voices) == count


def test_a_preset_voice_and_language_reach_the_request():
    payload = _request(LIBRA, language="de", voice="jon")
    assert (payload["voice"], payload["language"]) == ("jon", "de")


@pytest.mark.parametrize("model", [REVERB, LONGCAT])
def test_cloning_sends_the_transcript_and_asks_for_a_missing_one(model):
    payload = _request(
        model,
        language="en",
        audio_cpp_voice_ref=RECORDING,
        audio_cpp_reference_text="Exact words.",
    )
    assert payload["voice_ref"] == RECORDING
    assert payload["reference_text"] == "Exact words."
    with pytest.raises(ValueError, match="matching reference transcript"):
        _request(model, language="en", audio_cpp_voice_ref=RECORDING)


def test_irodori_v5_clones_without_a_transcript_and_names_its_language_as_an_option():
    payload = _request(
        IRODORI,
        language="ja",
        audio_cpp_voice_ref=RECORDING,
        audio_cpp_reference_text="Exact words.",
    )
    assert payload["voice_ref"] == RECORDING
    assert "reference_text" not in payload
    assert "language" not in payload
    assert payload["options"]["language"] == "ja"


def test_irodori_v5_reads_longer_text_than_the_earlier_models():
    text = "あ" * 300
    validate_segment_text_window(IRODORI, text)
    with pytest.raises(ValueError, match="256-token"):
        validate_segment_text_window("irodori_tts_v4_small_q8_0", text)
    with pytest.raises(ValueError, match="1024-token"):
        validate_segment_text_window(IRODORI, text * 4)


@pytest.mark.parametrize(
    ("family", "language", "limit"),
    [
        ("libra_tts", "en", 200),
        ("libra_tts", "ja", 120),
        ("reverb", "pl", 300),
        ("gigaedge_tts", "ru", 300),
        ("longcat_audiodit2", "en", 200),
        ("longcat_audiodit2", "zh", 60),
        ("irodori_tts_v5", "ja", 160),
    ],
)
def test_passages_are_kept_within_what_each_model_speaks_well(family, language, limit):
    assert narration_character_policy(family, language)[0] == limit


@pytest.mark.parametrize("model", [LIBRA, IRODORI, LONGCAT])
def test_a_speed_the_model_does_not_have_is_refused(model):
    language = package_metadata(model)["supported_languages"][0]
    assert "speed" not in _request(model, speed=1.3, language=language)
    with pytest.raises(ValueError, match="speed is unsupported"):
        _request(model, audio_cpp_speed=1.3, language=language)


@pytest.mark.parametrize(
    ("family", "option"),
    [
        ("libra_tts", "temperature"),
        ("libra_tts", "repetition_penalty"),
        ("irodori_tts_v5", "duration_scale"),
        ("reverb", "speed"),
    ],
)
def test_a_value_that_must_be_positive_is_never_zero(family, option):
    # The catalogue gives these a lowest value of 0; its text says above 0.
    with pytest.raises(ValueError, match="greater than 0"):
        validate_model_options(family, {option: 0})
    assert validate_model_options(family, {option: 0.9}) == {option: 0.9}
