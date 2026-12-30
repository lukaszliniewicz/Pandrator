"""Offline payload and catalogue contracts for audio.cpp 0.9.6.

The transcript rules were checked against a 0.9.6 server: PocketTTS Small,
ZONOS3, Sopro, Irodori, KugelAudio and Confucius4 reject a reference_text their
spec does not list, and VoxMel and M5-TTS VoiceClone refuse a reference
recording without one, and so does Fish Audio S2 Pro (500, "requires
reference_text option"). The capability review of 30 November found Magpie's
catalogue names refused ("stoll"); the short speaker names pass.
"""

from functools import partial
from types import SimpleNamespace

import pytest

from pandrator.logic import tts_handler
from pandrator.logic.audio_cpp_catalogue import package_metadata
from pandrator.logic.audio_cpp_inventory_data import (
    family_metadata,
    family_takes_reference_text,
    inventory,
)
from pandrator.logic.audio_cpp_parameters import (
    request_parameters_for_model,
    validate_model_options,
)
from pandrator.logic.audio_cpp_segmentation import (
    narration_character_policy,
    single_segment_options,
)
from pandrator.logic.audio_cpp_speech_payload import (
    _LINKED_REFERENCE_TRANSCRIPT_FAMILIES,
    _audio_cpp_language,
    _audio_cpp_selected_model_options,
    _build_audio_cpp_audio_payload,
    requires_reference_transcript,
)
from pandrator.logic.preset_voice_metadata import preset_voice_info
from pandrator.logic.tts_provider_profiles import (
    AUDIO_CPP_MODEL_CATALOG,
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
            input=text,
            instructions="",
            request_options={},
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


@pytest.mark.parametrize(
    "model",
    [
        "voxmel_tts_06b_q8_0",
        "m5_tts_50m_voiceclone_q8_0",
        "fish_audio_s2_pro_q8_0",
        "breeze_tts_2_q8_0",
        "fish_drama3_q4_backbone",
    ],
)
def test_models_that_need_the_transcript_refuse_a_recording_without_it(model):
    with pytest.raises(ValueError, match="matching reference transcript.*'Narrator'.*[Rr]eview"):
        _payload(model, voice="Narrator", audio_cpp_voice_ref=WAV_REFERENCE)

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

    with pytest.raises(ValueError, match="ultimate cloning needs the exact transcript.*'Narrator'"):
        _payload(model, voice="Narrator", audio_cpp_voice_ref=WAV_REFERENCE, **ultimate)
    # The same rule decides whether a project's copy without a transcript is replaced.
    assert requires_reference_transcript("voxcpm2", ultimate, model)
    assert requires_reference_transcript(
        "voxcpm2", {"audio_cpp_model_settings": {model: {"ultimate_clone": True}}}, model
    )
    assert not requires_reference_transcript("voxcpm2", {}, model)
    assert not requires_reference_transcript(
        "voxcpm2", {**ultimate, "audio_cpp_model_settings": {model: None}}, model
    )

    # A transcript saved the old way, in the options, is the transcript.
    legacy = _payload(
        model,
        audio_cpp_voice_ref=WAV_REFERENCE,
        audio_cpp_options={"ultimate_clone": True, "reference_text": TRANSCRIPT},
    )
    assert TRANSCRIPT in (
        legacy.get("reference_text"),
        legacy.get("options", {}).get("reference_text"),
    )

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


def _spec_option(family, name):
    return next(
        option for option in family_metadata(family)["options"]["request"] if option["name"] == name
    )


def test_magpie_sends_the_speaker_names_audio_cpp_knows():
    speakers = set(_spec_option("magpie_tts", "voice_id")["values"])
    assert speakers == {"Aria", "Jason", "John", "Leo", "Sofia"}
    # Every catalogue voice, legacy emotion variants included, reaches a known speaker.
    for model in ("magpie_tts_q8_0", "magpie_tts_orig"):
        for voice in AUDIO_CPP_MODEL_PRESETS[model]:
            payload = _payload(model, language="en", speaker=voice)
            assert payload["options"]["voice_id"] in speakers, voice
            assert "voice" not in payload
    payload = _payload(
        "magpie_tts_q8_0", language="de", speaker="Magpie-Multilingual.DE-DE.John Van Stan"
    )
    assert payload["options"]["voice_id"] == "John"
    assert payload["language"] == "de"
    for voice, sent in (
        ("Magpie-Multilingual.EN-US.Aria.Happy", "Aria"),
        ("Leo", "Leo"),
        ("2", "2"),
    ):
        assert _payload("magpie_tts_q8_0", speaker=voice)["options"]["voice_id"] == sent


def test_omnivoice_offers_each_option_once():
    parameters = request_parameters_for_model("omnivoice", "omnivoice_q8_0")
    for legacy, native in (
        ("duration", "duration_sec"),
        ("t_shift", "shift"),
        ("audio_chunk_duration", "audio_chunk_duration_sec"),
        ("audio_chunk_threshold", "audio_chunk_threshold_sec"),
    ):
        assert legacy in parameters and native not in parameters
    # A value saved under the spec's name is sent once, under the offered one.
    payload = _payload(
        "omnivoice_q8_0",
        audio_cpp_model_settings={"omnivoice_q8_0": {"shift": 0.2, "duration_sec": 3}},
    )
    assert payload["options"]["t_shift"] == 0.2
    assert payload["options"]["duration"] == 3
    assert "shift" not in payload["options"] and "duration_sec" not in payload["options"]
    with pytest.raises(ValueError, match="Conflicting audio.cpp options"):
        _payload(
            "omnivoice_q8_0",
            audio_cpp_model_settings={"omnivoice_q8_0": {"shift": 0.3, "t_shift": 0.2}},
        )


def test_options_pandrator_cannot_serve_are_not_offered():
    # MioTTS best-of-N needs a Qwen3-ASR model the Manager does not install.
    assert not [
        name
        for name in request_parameters_for_model("miotts", "miotts_1_7b_q8_0")
        if name.startswith("best_of_n")
    ]
    # IndexTTS2.0 refuses text_normalization=false; 2.5 can turn it off.
    assert "text_normalization" not in request_parameters_for_model("index_tts2", "index_tts2_q8_0")
    assert "text_normalization" in request_parameters_for_model("index_tts2", "index_tts2_5_q8_0")


def test_fireredtts3_defaults_that_depend_on_the_request_are_described():
    base = request_parameters_for_model("fireredtts3", "fireredtts3_base_q8_0")
    instruct = request_parameters_for_model("fireredtts3", "fireredtts3_instruct_q8_0")
    assert base["guidance_scale"]["default"] == 2
    assert "default" not in instruct["guidance_scale"]
    assert "1.2" in instruct["guidance_scale"]["default_note"]
    for parameters in (base, instruct):
        assert "default" not in parameters["text_chunk_size"]
        assert "80" in parameters["text_chunk_size"]["default_note"]
    magpie = request_parameters_for_model("magpie_tts", "magpie_tts_q8_0")["text_chunk_size"]
    assert "default" not in magpie and "100" in magpie["default_note"]
    notes = " ".join(
        package_metadata("fireredtts3_instruct_q8_0")["pandrator_features"]["capability_notes"]
    )
    assert "instruction field as the reference transcript" not in notes


def test_transcript_labels_follow_the_spec():
    labels = {}
    for package in inventory()["packages"]:
        metadata = package_metadata(package["id"])
        if metadata["voice_mode"] != "none":
            labels.setdefault(metadata["family"], set()).add(metadata["reference_text"])
    assert "unverified" not in set().union(*labels.values())
    for family in ("f5_tts", "glm_tts", "zipvoice"):
        assert _spec_option(family, "reference_text")["required"] is True
        assert labels[family] == {"required_with_reference"}, family


def test_the_catalogue_says_which_models_refuse_a_recording_without_its_transcript():
    # The voice pickers warn from this label, so it has to match what a run refuses.
    rows = [
        row
        for row in AUDIO_CPP_MODEL_CATALOG
        if row["voice_mode"] in {"cloning", "optional_cloning", "hybrid"}
    ]
    refused = {
        row["id"] for row in rows if requires_reference_transcript(row["family"], {}, row["id"])
    }
    labelled = {row["id"] for row in rows if row["reference_text"] == "required_with_reference"}
    assert labelled == refused
    assert {"breeze_tts_2_q8_0", "omnivoice_q8_0", "fish_drama3_q4_backbone"} <= labelled
    # CosyVoice3 accepts a recording alone, and VoxCPM2 needs the text for one option only.
    assert not {"cosyvoice3_q8_0", "voxcpm2_q8_0"} & labelled


def test_streaming_only_options_are_not_offered_and_old_values_are_dropped():
    for package in inventory()["packages"]:
        metadata = package_metadata(package["id"])
        if metadata["voice_mode"] == "none":
            continue
        parameters = request_parameters_for_model(metadata["family"], package["id"])
        assert not [name for name in parameters if name.startswith("stream_")], package["id"]
    payload = _payload(
        "voxcpm2_q8_0",
        audio_cpp_model_settings={"voxcpm2_q8_0": {"stream_chunk_policy": "eager", "seed": 3}},
    )
    assert "stream_chunk_policy" not in payload["options"]


def test_supertonic_offers_one_speed_control():
    parameters = request_parameters_for_model("supertonic", "supertonic_3_q8_0")
    assert "speaking_rate" in parameters and "speed" not in parameters
    assert validate_model_options("supertonic", {"speed": 1.1}) == {"speaking_rate": 1.1}


def test_moss_tts_v15_gets_a_language_name():
    for code, name in (("en", "English"), ("zh", "Chinese")):
        payload = _payload("moss_tts_v15_q8_0_codec_f16", language=code)
        assert payload["language"] == name


def test_pocket_and_irodori_descriptions_match_the_spec():
    max_tokens = request_parameters_for_model("pocket_tts", "pocket_tts_english_q8_0")["max_tokens"]
    assert "not generated audio" in max_tokens["description"]
    for model in ("irodori_tts_600m_v3_voicedesign_q8_0", "irodori_tts_v4_1_small_mf_q8_0"):
        assert package_metadata(model)["upstream_features"]["instructions"] is True


def test_vibevoice_text_goes_as_one_labelled_speaker_line():
    # 0.9.6 refuses text without "Speaker N:" lines (500) and drops any line
    # without its own label; one labelled line answered 200 on the server.
    text = "The keeper climbed the stairs.\nAt the top, the lamp was out."
    linked = {"audio_cpp_voice_ref": WAV_REFERENCE}
    for model in ("vibevoice_1_5b_q8_0", "vibevoice_7b_q8_0"):
        payload = _payload(model, text=text, language="en", **linked)
        assert payload["input"] == (
            "Speaker 1: The keeper climbed the stairs. At the top, the lamp was out."
        )
    # Other families keep the segment's own text.
    assert _payload("kokoro_82m_q8_0", text=text, language="en")["input"] == text
    # Through the real request path, performance compiler included.
    payload = tts_handler._build_audio_cpp_audio_payload(
        text, {"model": "vibevoice_1_5b_q8_0", "language": "en", **linked}, {}
    )
    assert payload["input"] == (
        "Speaker 1: The keeper climbed the stairs. At the top, the lamp was out."
    )


def test_vibevoice_clones_from_the_linked_reference_only():
    # No built-in voices upstream; an inline voice_ref with one labelled line
    # answered 200 on 0.9.6 and its pitch followed the reference.
    for model in ("vibevoice_1_5b_bf16", "vibevoice_1_5b_q8_0", "vibevoice_7b_q8_0"):
        metadata = package_metadata(model)
        assert metadata["voice_mode"] == "cloning"
        assert metadata["reference_audio"] == "required"
        assert metadata["reference_text"] == "not_used"
        assert "voice_cloning" in metadata["capabilities"]
        assert "prebuilt_voices" not in metadata["capabilities"]
    payload = _payload(
        "vibevoice_1_5b_q8_0",
        text="She opened the letter.",
        language="en",
        audio_cpp_voice_ref=WAV_REFERENCE,
        audio_cpp_reference_text=TRANSCRIPT,
    )
    assert payload == {
        "model": "vibevoice_1_5b_q8_0",
        "input": "Speaker 1: She opened the letter.",
        "response_format": "wav",
        "language": "en",
        "voice_ref": WAV_REFERENCE,
    }
    # Without a recording: a voice name is refused upstream, and no voice at all
    # would drift from block to block.
    for settings in ({}, {"speaker": "Alice"}):
        with pytest.raises(ValueError, match="requires a linked reference recording"):
            _payload("vibevoice_1_5b_q8_0", text="She opened the letter.", **settings)


@pytest.mark.parametrize(
    "model", ["voxmel_tts_06b_q8_0", "m5_tts_50m_voiceclone_q8_0", "fish_audio_s2_pro_q8_0"]
)
def test_a_transcript_saved_as_an_option_still_satisfies_the_check(model):
    # A transcript saved before the reference field existed lives in the
    # options; the request goes out with it instead of being refused.
    payload = _payload(
        model,
        audio_cpp_voice_ref=WAV_REFERENCE,
        audio_cpp_options={"reference_text": TRANSCRIPT},
    )
    sent = payload.get("reference_text") or payload.get("options", {}).get("reference_text")
    assert sent == TRANSCRIPT
    with pytest.raises(ValueError, match="matching reference transcript"):
        _payload(model, audio_cpp_voice_ref=WAV_REFERENCE, audio_cpp_options={})


def test_controls_for_other_tasks_are_not_speech_tuning():
    lfm3 = request_parameters_for_model("lfm3_audio", "lfm3_audio_2b_q8_0")
    for name in (
        "chat",
        "enable_thinking",
        "return_codes",
        "max_audio_tail_frames",
        "audio_chunk_mode",
        "text_temperature",
    ):
        assert name not in lfm3, name
    assert {"temperature", "top_k", "max_tokens"} <= set(lfm3)
    with pytest.raises(ValueError, match="Unknown audio.cpp option 'chat'"):
        validate_model_options("lfm3_audio", {"chat": True}, model_id="lfm3_audio_2b_q8_0")
    assert "return_codes" not in request_parameters_for_model("lfm2_audio", "lfm2_audio_1_5b_q8_0")
    # Encoding a reference returns an .npy artifact, never speech.
    for family, model in (
        ("zonos2", "zonos2_q8_0"),
        ("zonos3", "zonos3_mini_ptq"),
        ("zonos3", "zonos3_mini_ptq_raw_reference"),
    ):
        assert "encode_reference_only" not in request_parameters_for_model(family, model)


def test_zonos3_reference_mode_needs_the_raw_reference_package():
    assert "speaker_mode" not in request_parameters_for_model("zonos3", "zonos3_mini_ptq")
    raw = request_parameters_for_model("zonos3", "zonos3_mini_ptq_raw_reference")
    assert raw["speaker_mode"]["enum"] == ["embedding", "reference"]


def test_options_that_must_be_positive_refuse_zero():
    speed = request_parameters_for_model("cosyvoice3", "cosyvoice3_q8_0")["speed"]
    assert speed["exclusive_minimum"] == 0
    with pytest.raises(ValueError, match="greater than 0"):
        validate_model_options("cosyvoice3", {"speed": 0})
    assert validate_model_options("cosyvoice3", {"speed": 1.2}) == {"speed": 1.2}
    steps = request_parameters_for_model("voxcpm1", "voxcpm1_0_5b_q8_0")["num_inference_steps"]
    assert steps["minimum"] == 1


def test_package_tasks_follow_each_checkpoint():
    for model in ("m5_tts_50m_customvoice_f16", "m5_tts_50m_customvoice_q8_0"):
        metadata = package_metadata(model)
        assert metadata["tasks"] == ["tts"]
        assert metadata["upstream_features"]["voice_cloning"] is False
    assert package_metadata("m5_tts_50m_voiceclone_q8_0")["upstream_features"]["voice_cloning"]
    expected = {
        "mossformer2_se_48k_f32": ["s2s"],
        "mossformer2_sr_48k_f16": ["s2s"],
        "mossformer2_ss_16k_f16": ["sep"],
        "soulx_singer_svc_q8_0": ["svc"],
        "soulx_singer_svs_q8_0": ["music"],
    }
    for model, tasks in expected.items():
        assert package_metadata(model)["tasks"] == tasks, model
