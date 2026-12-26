"""The standalone Manager projection must match the app's catalogue authority."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from pandrator.logic.audio_cpp_catalogue import (
    catalogue_page,
    inventory,
    package_metadata,
)
from pandrator.logic.speech_performance import capabilities_for_model
from pandrator_manager.components.audiocpp import MODEL_PACKAGES
from pandrator_manager.components.catalog import _audio_cpp_models

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
PROJECTION_PATH = (
    REPOSITORY_ROOT / "pandrator_manager" / "audio_cpp_model_metadata.json"
)


def _projection() -> dict:
    return json.loads(PROJECTION_PATH.read_text(encoding="utf-8"))


def test_catalogue_metadata_does_not_import_the_compiler_or_provider_handler():
    script = """
import sys
from pandrator.logic.audio_cpp_catalogue import inventory, package_metadata

model_id = inventory()["packages"][0]["id"]
assert package_metadata(model_id)
assert "pandrator.logic.speech_performance" not in sys.modules
assert "pandrator.logic.tts_handler" not in sys.modules
"""
    subprocess.run([sys.executable, "-c", script], cwd=REPOSITORY_ROOT, check=True)


def test_generated_projection_matches_every_canonical_inventory_package():
    projection = _projection()
    package_ids = sorted(package["id"] for package in inventory()["packages"])

    assert projection["schema_version"] == 1
    assert projection["runtime_version"] == inventory()["runtime_version"]
    assert list(projection["models"]) == package_ids
    for model_id in package_ids:
        assert projection["models"][model_id] == package_metadata(model_id)


def test_manager_projects_canonical_metadata_for_every_installable_model():
    projection = _projection()
    models = {model.id: model for model in _audio_cpp_models()}

    assert set(models) == {
        model_id for model_id, package in MODEL_PACKAGES.items()
        if package.role == "model"
    }
    for model_id, model in models.items():
        canonical = projection["models"][model_id]
        # The Manager adds its own measured figures to what it projects.
        assert {k: v for k, v in model.model_info.items() if k != "measured"} == canonical
        assert model.capabilities == tuple(canonical["capabilities"])
        assert model.estimated_download_bytes == canonical["estimated_download_bytes"]
        assert model.license_name == canonical["license"]["name"]
        assert model.license_url == canonical["license"]["url"]


def test_runtime_capabilities_distinguish_qwen_variants():
    base = package_metadata("qwen3_tts_1_7b_base_q8_0")
    custom = package_metadata("qwen3_tts_1_7b_customvoice_q8_0")
    design = package_metadata("qwen3_tts_1_7b_voicedesign_q8_0")

    assert base["voice_mode"] == "cloning"
    assert {"voice_cloning"} <= set(base["capabilities"])
    assert not {"prebuilt_voices", "instructions", "emotion_control"} & set(
        base["capabilities"]
    )

    assert custom["voice_mode"] == "prebuilt"
    assert {"prebuilt_voices", "instructions", "emotion_control"} <= set(
        custom["capabilities"]
    )
    assert not {"voice_cloning", "voice_design"} & set(custom["capabilities"])

    assert design["voice_mode"] == "design"
    assert {"voice_design", "instructions", "emotion_control"} <= set(
        design["capabilities"]
    )
    assert not {"voice_cloning", "prebuilt_voices"} & set(design["capabilities"])


def test_qwen_base_license_urls_match_each_variant_in_manager_projection():
    projection = _projection()
    manager_models = {model.id: model for model in _audio_cpp_models()}
    expected_licenses = {
        "qwen3_tts_0_6b_base_q8_0": {
            "name": "Apache-2.0",
            "url": "https://huggingface.co/Qwen/Qwen3-TTS-12Hz-0.6B-Base",
            "commercial_use": "permitted",
        },
        "qwen3_tts_1_7b_base_q8_0": {
            "name": "Apache-2.0",
            "url": "https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-Base",
            "commercial_use": "permitted",
        },
    }

    for model_id, expected in expected_licenses.items():
        assert projection["models"][model_id]["license"] == expected
        assert manager_models[model_id].license_url == expected["url"]


def test_expressive_profile_marks_reference_use_only_when_audio_is_required():
    base = package_metadata("qwen3_tts_1_7b_base_q8_0")
    custom = package_metadata("qwen3_tts_1_7b_customvoice_q8_0")
    design = package_metadata("qwen3_tts_1_7b_voicedesign_q8_0")
    pocket = package_metadata("pocket_tts_english_q8_0")
    breeze = package_metadata("breeze_tts_2_q8_0")

    assert base["reference_audio"] == "required"
    assert base["expressive_capabilities"]["uses_reference"] is True

    for model in (custom, design):
        assert model["reference_audio"] == "not_used"
        assert model["expressive_capabilities"]["uses_reference"] is False

    assert pocket["voice_mode"] == "hybrid"
    assert pocket["reference_audio"] == "optional"
    assert pocket["expressive_capabilities"]["uses_reference"] is False

    assert breeze["voice_mode"] == "optional_cloning"
    assert breeze["reference_audio"] == "optional"
    assert breeze["upstream_features"]["instructions"] is True
    assert breeze["expressive_capabilities"]["uses_reference"] is False


def test_chatterbox_turbo_does_not_gain_emotion_or_instruction_controls():
    standard = package_metadata("chatterbox_q8_0")
    turbo = package_metadata("chatterbox_turbo_q8_0")

    assert standard["voice_mode"] == "cloning"
    assert "voice_cloning" in standard["capabilities"]
    assert standard["upstream_features"]["voice_conversion"] is True
    assert "voice_conversion" not in standard["capabilities"]
    assert turbo["voice_mode"] == "prebuilt"
    assert {"prebuilt_voices", "vocal_events"} <= set(turbo["capabilities"])
    assert not {
        "voice_cloning",
        "instructions",
        "emotion_control",
    } & set(turbo["capabilities"])
    assert turbo["upstream_features"]["vocal_events"] is True
    assert turbo["pandrator_features"]["emotion_control"] == "none"
    assert turbo["pandrator_features"]["instructions"] == "none"


def test_firered_base_and_instruct_keep_distinct_modes_and_controls():
    base = package_metadata("fireredtts3_base_q8_0")
    instruct = package_metadata("fireredtts3_instruct_q8_0")

    assert base["voice_mode"] == "cloning"
    assert base["capabilities"] == ["multilingual", "voice_cloning"]
    assert instruct["voice_mode"] == "optional_cloning"
    assert {
        "voice_cloning",
        "voice_design",
        "instructions",
        "emotion_control",
    } <= set(instruct["capabilities"])
    assert instruct["pandrator_features"]["instruction_scope"] == "request"
    fire_red_notes = instruct["pandrator_features"]["capability_notes"]
    # audio.cpp 0.9.6 takes the transcript as reference_text, not in the
    # instruction slot as 0.8.1 did; directions apply only to voice design.
    assert any(
        "only without reference audio, where it designs the voice" in note
        and "without delivery directions" in note
        for note in fire_red_notes
    )
    assert not any("instruction field" in note for note in fire_red_notes)


def test_audio_cpp_projection_exposes_profile_scope_context_and_safe_notes():
    for package in inventory()["packages"]:
        model = package_metadata(package["id"])
        profile = capabilities_for_model(
            package["id"],
            backend="audio_cpp",
            family=package["family"],
            voice_mode=model["voice_mode"],
            backend_version=inventory()["runtime_version"],
        )
        features = model["pandrator_features"]
        assert features["instruction_scope"] == (
            ", ".join(profile["instruction_scope"]) or "none"
        )
        assert features["semantic_context"] == profile["semantic_context"]
        assert isinstance(features["capability_notes"], list)
        assert all(isinstance(note, str) for note in features["capability_notes"])
        assert all(note in features["capability_notes"] for note in profile["notes"])
        assert all(
            not any(
                marker in note.casefold()
                for marker in ("http://", "https://", "api_key", "api key", "base_url", "secret")
            )
            for note in features["capability_notes"]
        )
        json.dumps(model)


def test_emotions_alias_matches_canonical_emotion_control_filter():
    canonical = catalogue_page(capability="emotion_control", limit=100)
    alias = catalogue_page(capability="emotions", limit=100)

    assert alias["total"] == canonical["total"]
    assert [item["id"] for item in alias["items"]] == [
        item["id"] for item in canonical["items"]
    ]
