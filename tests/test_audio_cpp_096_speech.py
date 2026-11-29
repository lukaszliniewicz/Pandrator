"""Offline payload and catalogue contracts for audio.cpp 0.9.6.

The transcript rules were checked against a 0.9.6 server: PocketTTS Small,
ZONOS3, Sopro, Irodori, KugelAudio and Confucius4 reject a reference_text their
spec does not list, and VoxMel and M5-TTS VoiceClone refuse a reference
recording without one.
"""

from functools import partial
from types import SimpleNamespace

import pytest

from pandrator.logic.audio_cpp_catalogue import package_metadata
from pandrator.logic.audio_cpp_inventory_data import family_takes_reference_text, inventory
from pandrator.logic.audio_cpp_parameters import validate_model_options
from pandrator.logic.audio_cpp_segmentation import (
    REVIEWED_RUNTIME,
    narration_character_policy,
    single_segment_options,
)
from pandrator.logic.audio_cpp_speech_payload import (
    _LINKED_REFERENCE_TRANSCRIPT_FAMILIES,
    _audio_cpp_language,
    _audio_cpp_selected_model_options,
    _build_audio_cpp_audio_payload,
)
from pandrator.logic.preset_voice_metadata import preset_voice_info
from pandrator.logic.tts_provider_profiles import (
    AUDIO_CPP_MODEL_DEFAULT_VOICES,
    AUDIO_CPP_MODEL_PRESETS,
)

WAV_REFERENCE = {"type": "base64", "data": "data:audio/wav;base64,UklGRg=="}
TRANSCRIPT = "The lighthouse keeper climbed the narrow stairs each evening."


def _metadata(model, endpoint):
    return package_metadata(model)


def _payload(model, *, text="Hello there.", **settings):
    def compile_request(text, settings, endpoint):
        return SimpleNamespace(
            input=text, instructions="", request_options={},
            capabilities={"instruction_transport": "options.instruct"},
        )

    return _build_audio_cpp_audio_payload(
        text,
        {"model": model, **settings},
        {},
        model_metadata=_metadata,
        model_language=partial(_audio_cpp_language, model_metadata=_metadata),
        selected_model_options=partial(
            _audio_cpp_selected_model_options, validate_options=validate_model_options
        ),
        validate_options=validate_model_options,
        get_performance_compiler=lambda: compile_request,
    )


def test_reviewed_runtime_is_0_9_6():
    assert REVIEWED_RUNTIME == "0.9.6"


@pytest.mark.parametrize(
    "model",
    [
        "zonos2_q8_0",
        "zonos3_mini_ptq",
        "pocket_tts_small_english_18m_refl_f32",
        "sopro_v2_turbo_f16",
        "irodori_tts_500m_v3_q8_0",
        "confucius4_tts_orig",
        "chatterbox_q8_0",
    ],
)
def test_models_without_a_transcript_field_get_the_recording_alone(model):
    payload = _payload(
        model,
        speed=1.0,
        audio_cpp_voice_ref=WAV_REFERENCE,
        audio_cpp_reference_text=TRANSCRIPT,
        audio_cpp_options={"reference_text": TRANSCRIPT},
    )

    assert payload["voice_ref"] == WAV_REFERENCE
    assert "reference_text" not in payload
    assert "reference_text" not in payload.get("options", {})


@pytest.mark.parametrize("model", ["voxmel_tts_06b_q8_0", "m5_tts_50m_voiceclone_q8_0"])
def test_models_that_need_the_transcript_refuse_a_recording_without_it(model):
    with pytest.raises(ValueError, match="matching reference transcript"):
        _payload(model, audio_cpp_voice_ref=WAV_REFERENCE)

    payload = _payload(
        model, audio_cpp_voice_ref=WAV_REFERENCE, audio_cpp_reference_text=TRANSCRIPT
    )
    assert payload["reference_text"] == TRANSCRIPT
    assert payload["voice_ref"] == WAV_REFERENCE


def test_the_transcript_follows_each_family_spec():
    # A family that must have the transcript can only get it if its spec reads one.
    assert all(family_takes_reference_text(f) for f in _LINKED_REFERENCE_TRANSCRIPT_FAMILIES)
    for package in inventory()["packages"]:
        metadata = package_metadata(package["id"])
        if metadata["reference_text"] != "not_used":
            assert family_takes_reference_text(metadata["family"]), package["id"]
    for family in ("sopro_tts", "irodori_tts", "kugelaudio", "confucius4_tts", "index_tts2"):
        assert not family_takes_reference_text(family)
    assert package_metadata("sopro_v2_turbo_f16")["reference_text"] == "not_used"
    assert family_takes_reference_text("voxcpm2")


def test_voxcpm2_sends_the_transcript_for_ultimate_cloning_only_when_it_can():
    model = "voxcpm2_q8_0"
    ultimate = {"audio_cpp_options": {"ultimate_clone": True}}

    payload = _payload(
        model, audio_cpp_voice_ref=WAV_REFERENCE, audio_cpp_reference_text=TRANSCRIPT, **ultimate
    )
    assert payload["reference_text"] == TRANSCRIPT
    assert payload["options"]["ultimate_clone"] is True

    with pytest.raises(ValueError, match="ultimate cloning needs the exact transcript"):
        _payload(model, audio_cpp_voice_ref=WAV_REFERENCE, **ultimate)

    # A model-wide setting means nothing for a voice without a recording.
    plain = _payload(model, **ultimate)
    assert "ultimate_clone" not in plain.get("options", {})
    assert "voice_ref" not in plain


@pytest.mark.parametrize(
    ("model", "voice_mode", "reference_audio", "reference_text"),
    [
        ("kugelaudio_0_open_q8_0", "prebuilt", "not_used", "not_used"),
        ("pocket_tts_small_english_18m_refl_f32", "hybrid", "optional", "not_used"),
        ("zonos2_q8_0", "cloning", "required", "not_used"),
        ("zonos3_mini_ptq", "cloning", "required", "not_used"),
        ("voxmel_tts_06b_q8_0", "cloning", "required", "required_with_reference"),
        ("m5_tts_50m_voiceclone_q8_0", "cloning", "required", "required_with_reference"),
        ("m5_tts_50m_customvoice_q8_0", "prebuilt", "not_used", "not_used"),
        ("tiny_voca_orig", "prebuilt", "not_used", "not_used"),
        ("lfm3_audio_2b_q8_0", "prebuilt", "not_used", "not_used"),
        ("audio8_tts_realistic_0_6b_q8_0", "cloning", "required", "recommended_with_reference"),
    ],
)
def test_new_and_changed_models_describe_voices_licence_and_install(
    model, voice_mode, reference_audio, reference_text
):
    metadata = package_metadata(model)

    assert metadata["voice_mode"] == voice_mode
    assert metadata["reference_audio"] == reference_audio
    assert metadata["reference_text"] == reference_text
    assert metadata["license"]["name"] != "Not verified"
    assert metadata["package_availability"]["status"] == "installable"
    assert ("voice_cloning" in metadata["capabilities"]) is (voice_mode != "prebuilt")


def test_new_built_in_voices_are_listed_labelled_and_defaulted():
    lfm3 = "lfm3_audio_2b_q8_0"
    assert len(AUDIO_CPP_MODEL_PRESETS[lfm3]) == 38
    assert AUDIO_CPP_MODEL_DEFAULT_VOICES[lfm3] == "american_english_female"
    polish = preset_voice_info("lfm3_audio", lfm3, "polish_female")
    assert (polish["display_name"], polish["language_code"]) == ("Polish · Female", "pl")
    assert preset_voice_info("lfm3_audio", lfm3, "british_english_male")["language_code"] == "en-gb"

    assert AUDIO_CPP_MODEL_PRESETS["tiny_voca_orig"] == ["M2", "F2"]
    assert AUDIO_CPP_MODEL_DEFAULT_VOICES["tiny_voca_orig"] == "M2"
    assert preset_voice_info("tiny_voca", "tiny_voca_orig", "F2")["gender"] == "female"
    assert AUDIO_CPP_MODEL_PRESETS["pocket_tts_small_english_18m_refl_f32"] == ["alba"]
    assert AUDIO_CPP_MODEL_PRESETS["m5_tts_50m_customvoice_q8_0"] == ["1"]
    assert "m5_tts_50m_voiceclone_q8_0" not in AUDIO_CPP_MODEL_PRESETS


@pytest.mark.parametrize(
    ("family", "latin", "cjk"),
    [
        ("voxmel_tts", 300, 100),
        ("m5_tts", 300, 120),
        ("lfm3_audio", 300, 120),
        ("zonos2", 250, 70),
        ("zonos3", 300, 300),
        ("tiny_voca", 400, 400),
        ("pocket_tts_small", 200, 200),
    ],
)
def test_new_family_targets_stay_inside_one_request(family, latin, cjk):
    assert narration_character_policy(family, "en")[0] == latin
    assert narration_character_policy(family, "zh")[0] == cjk
    assert narration_character_policy(family, "yue")[0] == cjk

    # The whole segment goes as one native chunk: no second split inside.
    options = single_segment_options(family, "a" * latin, {})
    assert options["text_chunk_size"] >= latin


def test_miotts_is_installable_with_its_codec_as_a_component():
    # The Manager installs MioCodec with MioTTS and points the server at it.
    metadata = package_metadata("miotts_1_7b_q8_0")
    assert metadata["package_availability"]["status"] == "installable"
    assert "MioCodec" in metadata["package_availability"]["reason"]
    assert "dependency_binding" not in metadata["pandrator_features"]
    for codec in ("miocodec_q8_0", "miocodec_f16", "miocodec_orig"):
        assert package_metadata(codec)["entry_role"] == "component"


def test_every_offered_speech_model_names_its_licence():
    unverified = [
        package["id"]
        for package in inventory()["packages"]
        if (metadata := package_metadata(package["id"]))["entry_role"] == "model"
        and metadata["voice_mode"] != "none"
        and metadata["package_availability"]["status"] in {"installable", "manual_setup"}
        and metadata["license"]["name"] == "Not verified"
    ]
    assert unverified == []
    # Read from the authors' own cards and licences on 29 November 2026.
    expected = {
        "echo_tts_q8_0": "noncommercial",
        "zipvoice_distill_q8_0": "noncommercial",
        "outetts_1_0_1b_q8_0": "noncommercial",
        "habibi_unified": "noncommercial",
        "habibi_alg": "unknown",
        "higgs_audio_tts_4b_q8_0": "conditional",
        "index_tts2_5_q8_0": "conditional",
        "neutts_2e_orig": "conditional",
        "miotts_1_7b_q8_0": "permitted",
    }
    for model, commercial_use in expected.items():
        assert package_metadata(model)["license"]["commercial_use"] == commercial_use, model
    # A variant nobody could read stays unverified rather than inheriting its family's.
    assert package_metadata("irodori_tts_v4_1_anime_q8_0")["license"]["name"] == "Not verified"
