"""Offline contracts for audio.cpp 0.9.7: glibc floors, catalogue, voices, payload.

Checked against a real 0.9.7 CPU server on 1 December 2026 through
Pandrator's own request builder (``validation/data-model/bench/A097-smoke``).
KittenTTS 2 Mini answered 500 "Kitten voice en.eleanor does not belong to
language de" for a German text with an English voice, and 500 "Kitten
Japanese text requires the upstream G2P" for Japanese. PocketTTS Greek
answered 500 "PocketTTS session prepare() requires a session voice" with no
voice and 200 with ``eleni``. kale-tts-1 Nano and Tiny, KittenTTS 2 Mini and
PocketTTS Greek all synthesised through the builder; Mini 0.8 answered with
Leo for a request that named no voice. A MOSS VoiceGen seed of -1 is read as
random.
"""

from __future__ import annotations

import tarfile
from pathlib import Path
from unittest import mock

import pytest

from pandrator.logic.audio_cpp_segmentation import REVIEWED_RUNTIME
from pandrator_manager.components import builtin_registry
from pandrator_manager.context import ManagerContext, WorkspaceLayout
from pandrator_manager.models import ComputeVariant, DesiredComponentState
from pandrator_manager.preflight import HostPreflight


def test_reviewed_runtime_is_the_pinned_one():
    assert REVIEWED_RUNTIME == "0.9.9"


def _stage_checks(tmp_path: Path, system: str, detected_glibc, compute=ComputeVariant.CPU):
    """Evaluate the preflight checks for a real audio.cpp stage plan."""

    layout = WorkspaceLayout.from_value(tmp_path / f"workspace-{system}")
    layout.ensure_base_directories()
    context = ManagerContext(
        layout=layout,
        system=system,
        architecture="x86_64",
        environment={},
    )
    registry = builtin_registry()
    definition = registry.definition("audio_cpp")
    driver = registry.driver("audio_cpp")
    desired = DesiredComponentState(
        compute=compute,
        options={"models": ["qwen3_tts_1_7b_base_q8_0"]},
    )
    inspection = driver.inspect(context, definition, desired)
    tasks = driver.plan_install(context, definition, desired, inspection)
    preflight = HostPreflight(context, registry)
    with mock.patch(
        "pandrator_manager.components.host.host_glibc_version",
        return_value=detected_glibc,
    ):
        return preflight.evaluate(desired={"audio_cpp": desired}, tasks=tasks)


def test_glibc_check_fails_a_linux_host_below_the_floor(tmp_path: Path):
    # B2. Ubuntu 22.04 and Debian 12 are below 2.38, which 0.9.7 needs.
    checks = _stage_checks(tmp_path, "Linux", (2, 35))
    glibc = next(check for check in checks if check.code == "glibc.audio_cpp")
    assert glibc.status == "error"
    assert "2.38" in glibc.message
    assert "2.35" in glibc.message
    assert glibc.details == {"minimum_glibc": "2.38", "host_glibc": "2.35"}


def test_glibc_check_passes_a_new_enough_linux_host(tmp_path: Path):
    checks = _stage_checks(tmp_path, "Linux", (2, 43))
    glibc = next(check for check in checks if check.code == "glibc.audio_cpp")
    assert glibc.status == "pass"
    assert "2.43" in glibc.message


def test_glibc_check_warns_when_the_host_version_is_unknown(tmp_path: Path):
    checks = _stage_checks(tmp_path, "Linux", None)
    glibc = next(check for check in checks if check.code == "glibc.audio_cpp")
    assert glibc.status == "warning"
    assert glibc.details == {"minimum_glibc": "2.38", "host_glibc": None}


def test_windows_plan_has_no_glibc_check(tmp_path: Path):
    checks = _stage_checks(tmp_path, "Windows", (2, 35))
    assert not [check for check in checks if check.code.startswith("glibc.")]


def test_host_glibc_version_reads_the_running_c_library(monkeypatch):
    from pandrator_manager.components import host

    # raising=False: Windows' os has no confstr to replace.
    monkeypatch.setattr(
        host.os, "confstr", lambda name: "glibc 2.39" if name else None, raising=False
    )
    assert host.host_glibc_version() == (2, 39)

    def unusable(_name):
        raise ValueError("unknown variable name")

    monkeypatch.setattr(host.os, "confstr", unusable)
    assert host.host_glibc_version() is None

    monkeypatch.setattr(host.os, "confstr", lambda _name: "musl 1.2")
    assert host.host_glibc_version() is None

    monkeypatch.delattr(host.os, "confstr")
    assert host.host_glibc_version() is None


def test_glibc_floor_script_reports_none_for_an_archive_without_elf(tmp_path, capsys):
    # B4. Only the no-ELF path is built here; real archives are measured by
    # running the script, not by a fixture.
    script = pytest.importorskip("scripts.audio_cpp_glibc_floor")
    archive = tmp_path / "runtime.tar.gz"
    payload = tmp_path / "readme.txt"
    payload.write_text("no executables here\n", encoding="utf-8")
    with tarfile.open(archive, "w:gz") as output:
        output.add(payload, arcname="runtime/readme.txt")

    assert script.main([str(archive)]) == 0
    assert capsys.readouterr().out.strip() == "runtime.tar.gz none"


EXCLUDED_PACKAGES = (
    "chotu_tts_v0_3_f32",
    "longcat_audiodit2_nar_3_5b_dmdr_f16",
    "qwen3_tts_0_6b_customvoice_bf16",
    "qwen3_tts_0_6b_customvoice_q8_0",
    "yue2_rs_ftw_4_6b_bf16",
    "yue2_rs_ftw_4_6b_q8_0",
)


def test_new_speech_packages_are_installable_and_excluded_ones_are_not():
    # C1.
    from pandrator_manager.components.audiocpp import MODEL_PACKAGES

    for package_id in (
        "kale_tts_1_nano_f32",
        "kale_tts_1_tiny_f32",
        "kitten_tts_2_mini_f32",
        "pocket_tts_greek_bf16",
        "pocket_tts_greek_q8_0",
    ):
        assert package_id in MODEL_PACKAGES
    for package_id in EXCLUDED_PACKAGES:
        assert package_id not in MODEL_PACKAGES


def test_excluded_packages_are_catalogued_only_on_both_sides():
    # C1 (application side). The Manager refuses them at admission; the app
    # must not offer them as installable voices either.
    from pandrator.logic.audio_cpp_catalogue import (
        CATALOGUE_ONLY_PACKAGES as APP_EXCLUDED,
    )
    from pandrator.logic.audio_cpp_catalogue import package_metadata, speech_model_catalog
    from pandrator.logic.tts_provider_profiles import AUDIO_CPP_MODEL_CATALOG
    from pandrator_manager.audio_cpp_inventory import (
        CATALOGUE_ONLY_PACKAGES as MANAGER_EXCLUDED,
    )

    assert set(MANAGER_EXCLUDED) == set(APP_EXCLUDED) == set(EXCLUDED_PACKAGES)
    offered = {item["id"] for item in AUDIO_CPP_MODEL_CATALOG}
    listed = {item["id"] for item in speech_model_catalog()}
    for package_id in EXCLUDED_PACKAGES:
        assert package_id not in offered
        assert package_id not in listed
        assert package_metadata(package_id)["package_availability"]["status"] == ("catalogued_only")


def test_yue2_ftw_carries_its_makers_licence():
    # Every version of it is CC BY-NC-SA 4.0, unlike the 3B it grew from.
    from pandrator.logic.audio_cpp_catalogue import package_metadata

    for package_id, card in (
        ("yue2_rs_ftw_4_6b_q8_0", "YuE2-RS-FTW-4.6B"),
        ("yue2_rs_ftw_4_6b_v2_q8_0", "YuE2-RS-FTW-4.6B_v2"),
        ("yue2_rs_ftw_4_6b_v2_bf16", "YuE2-RS-FTW-4.6B_v2"),
    ):
        assert package_metadata(package_id)["license"] == {
            "name": "CC-BY-NC-SA-4.0",
            "url": f"https://huggingface.co/goldhub/{card}",
            "commercial_use": "noncommercial",
        }
    assert package_metadata("yue2_main_q8_0")["license"]["name"] == "CC-BY-NC-4.0"


def test_phonon_40m_checkpoints_carry_their_own_licence_and_languages():
    # The family's own values are the English 31m checkpoint's, which allows
    # commercial use.
    from pandrator.logic.audio_cpp_catalogue import catalogue_page, package_metadata
    from pandrator.logic.preset_voice_metadata import preset_voice_info

    expected = {
        "gradium_phonon_40m_fr_q8_0": ["fr"],
        "gradium_phonon_40m_multilingual_q8_0": ["de", "en", "es", "fr", "pt"],
        "gradium_phonon_40m_pl_q8_0": ["pl"],
        "gradium_phonon_40m_ja_q8_0": ["ja"],
    }
    for package_id, languages in expected.items():
        metadata = package_metadata(package_id)
        assert metadata["license"]["name"] == "CC-BY-NC-4.0"
        assert metadata["license"]["commercial_use"] == "noncommercial"
        assert "phonon-40m" in metadata["license"]["url"]
        assert sorted(metadata["supported_languages"]) == languages
        assert sorted(metadata["language_support"]["languages"]) == languages
    french = preset_voice_info("gradium_phonon", "gradium_phonon_40m_fr_q8_0", "default")
    assert (french["language_code"], french["supported_languages"]) == ("fr", ["fr"])
    several = preset_voice_info("gradium_phonon", "gradium_phonon_40m_multilingual_q8_0", "default")
    assert several["multilingual"] and several["language_code"] == ""
    english = package_metadata("gradium_phonon_31m_en_q8_0")
    assert english["license"]["name"] == "Apache-2.0"
    assert english["supported_languages"] == ["en"]

    def ids(**filters):
        page = catalogue_page(family="gradium_phonon", limit=100, **filters)
        return {item["id"] for item in page["items"]}

    assert not set(expected) & ids(commercial_use="permitted")
    assert set(expected) <= ids(commercial_use="noncommercial")
    assert set(expected) & ids(language="fr") == {
        "gradium_phonon_40m_fr_q8_0",
        "gradium_phonon_40m_multilingual_q8_0",
    }
    assert ids(language="de") & set(expected) == {"gradium_phonon_40m_multilingual_q8_0"}


@pytest.mark.parametrize("package_id", EXCLUDED_PACKAGES)
def test_catalogue_only_packages_are_refused_at_admission(package_id):
    # C2.
    from pandrator_manager.audio_cpp_inventory import (
        CATALOGUE_ONLY_PACKAGES,
        InventoryError,
        _family_rows,
        _parse_package,
        load_audio_cpp_inventory,
    )

    payload = load_audio_cpp_inventory()
    rows = {row["id"]: row for row in payload["packages"]}
    families = _family_rows(payload)
    with pytest.raises(InventoryError) as raised:
        _parse_package(rows[package_id], families)
    assert "catalogued only" in str(raised.value)
    assert CATALOGUE_ONLY_PACKAGES[package_id] in str(raised.value)


def test_family_language_lists_no_longer_overclaim_for_the_new_models():
    # D1.
    from pandrator.logic.audio_cpp_catalogue import package_metadata

    assert package_metadata("kitten_tts_mini_0_8_orig")["supported_languages"] == ["en"]
    kitten2 = package_metadata("kitten_tts_2_mini_f32")["supported_languages"]
    assert len(kitten2) == 15
    assert "ja" not in kitten2
    assert set(kitten2) == {
        "en",
        "de",
        "es",
        "it",
        "pt",
        "ru",
        "hi",
        "fr",
        "da",
        "fi",
        "ko",
        "nl",
        "sv",
        "sw",
        "tr",
    }
    for package_id in ("pocket_tts_greek_bf16", "pocket_tts_greek_q8_0"):
        assert package_metadata(package_id)["supported_languages"] == ["el"]
    for package_id in ("kale_tts_1_nano_f32", "kale_tts_1_tiny_f32"):
        assert package_metadata(package_id)["supported_languages"] == ["en-gb", "en-us"]


def test_new_model_voice_lists_come_from_their_own_specs():
    # D2.
    from pandrator.logic.preset_voice_metadata import CLASSIC_KITTEN_PRESETS
    from pandrator.logic.tts_provider_profiles import AUDIO_CPP_MODEL_PRESETS

    assert set(AUDIO_CPP_MODEL_PRESETS["kitten_tts_mini_0_8_orig"]) == set(CLASSIC_KITTEN_PRESETS)
    kitten2 = AUDIO_CPP_MODEL_PRESETS["kitten_tts_2_mini_f32"]
    assert len(kitten2) == 113
    assert all("." in voice for voice in kitten2)
    assert not [voice for voice in kitten2 if voice.startswith("ja.")]
    for package_id in ("kale_tts_1_nano_f32", "kale_tts_1_tiny_f32"):
        assert AUDIO_CPP_MODEL_PRESETS[package_id] == [
            "kenzie",
            "simone",
            "amy",
            "frankie",
            "darlene",
            "owen",
            "toby",
            "jack",
            "earl",
            "magnus",
        ]
    for package_id in ("pocket_tts_greek_bf16", "pocket_tts_greek_q8_0"):
        assert AUDIO_CPP_MODEL_PRESETS[package_id] == ["eleni"]


def test_new_model_default_voices_are_pinned():
    # D3. Mini 0.8 gave expr-voice-2-f on 0.9.7 data before this pin.
    from pandrator.logic.tts_provider_profiles import AUDIO_CPP_MODEL_DEFAULT_VOICES

    assert AUDIO_CPP_MODEL_DEFAULT_VOICES["kitten_tts_mini_0_8_orig"] == "expr-voice-5-m"
    assert AUDIO_CPP_MODEL_DEFAULT_VOICES["kitten_tts_2_mini_f32"] == "en.eleanor"
    assert AUDIO_CPP_MODEL_DEFAULT_VOICES["kale_tts_1_nano_f32"] == "kenzie"
    assert AUDIO_CPP_MODEL_DEFAULT_VOICES["kale_tts_1_tiny_f32"] == "kenzie"
    assert AUDIO_CPP_MODEL_DEFAULT_VOICES["pocket_tts_greek_bf16"] == "eleni"
    assert AUDIO_CPP_MODEL_DEFAULT_VOICES["pocket_tts_greek_q8_0"] == "eleni"


def _decorated_service() -> dict:
    from pandrator.logic.preset_voice_metadata import decorate_preset_voices
    from pandrator.logic.tts_provider_profiles import AUDIO_CPP_MODEL_PRESETS

    service = {
        "model_catalog": [
            {"id": "kitten_tts_2_mini_f32", "family": "kitten_tts", "voice_mode": "prebuilt"},
            {"id": "kitten_tts_mini_0_8_orig", "family": "kitten_tts", "voice_mode": "prebuilt"},
            {"id": "kale_tts_1_nano_f32", "family": "kale_tts", "voice_mode": "prebuilt"},
            {"id": "pocket_tts_greek_q8_0", "family": "pocket_tts", "voice_mode": "hybrid"},
        ],
        "voice_catalogues": {
            model_id: list(AUDIO_CPP_MODEL_PRESETS[model_id])
            for model_id in (
                "kitten_tts_2_mini_f32",
                "kitten_tts_mini_0_8_orig",
                "kale_tts_1_nano_f32",
                "pocket_tts_greek_q8_0",
            )
        },
    }
    decorate_preset_voices(service)
    return service


def test_decorated_voices_only_claim_the_language_they_speak():
    # D4.
    service = _decorated_service()
    defaults = service["default_voices_by_language"]
    assert defaults["kitten_tts_2_mini_f32"]["en"] == "en.eleanor"
    assert defaults["kitten_tts_2_mini_f32"]["de"] == "de.diana"
    assert "kitten_tts_mini_0_8_orig" not in defaults
    assert defaults["kale_tts_1_nano_f32"] == {
        "en": "kenzie",
        "en-us": "kenzie",
        "en-gb": "amy",
    }
    assert defaults["pocket_tts_greek_q8_0"] == {"el": "eleni"}

    metadata = service["voice_metadata"]
    felix = metadata["kitten_tts_2_mini_f32:de.felix"]
    assert felix["display_name"] == "Felix"
    assert felix["language_code"] == "de"
    assert metadata["kale_tts_1_nano_f32:amy"]["accent"] == "British"
    assert metadata["kale_tts_1_nano_f32:kenzie"]["accent"] == "American"
    assert metadata["pocket_tts_greek_q8_0:eleni"]["display_name"] == "Eleni"
    # The other PocketTTS packages keep their English voices untouched.
    assert "pocket_tts_greek_q8_0:alba" not in metadata


def _payload(model: str, text: str = "She opened the letter slowly.", **settings):
    from pandrator.logic import tts_handler

    return tts_handler._build_audio_cpp_audio_payload(text, {"model": model, **settings}, {})


GERMAN = "Sie öffnete den Brief langsam, aus Angst vor dem, was darin stehen könnte."
JAPANESE = "彼女はゆっくりと手紙を開けた。"


def test_kitten2_refuses_a_voice_that_speaks_another_language():
    # E1. A 0.9.7 server answers 500 for this request (smoke kitten2_mismatch).
    with pytest.raises(ValueError) as raised:
        _payload("kitten_tts_2_mini_f32", GERMAN, language="de", speaker="en.eleanor")
    assert "English" in str(raised.value)
    assert "German" in str(raised.value)
    assert "en.eleanor" in str(raised.value)


def test_kitten2_sends_the_voice_its_language_needs():
    # E2. A 0.9.7 server picks de.diana for German and accepts explicit de.felix.
    assert _payload("kitten_tts_2_mini_f32", GERMAN, language="de")["voice"] == "de.diana"
    assert _payload("kitten_tts_2_mini_f32", language="en")["voice"] == "en.eleanor"
    assert (
        _payload("kitten_tts_2_mini_f32", GERMAN, language="de", speaker="de.felix")["voice"]
        == "de.felix"
    )


def test_kitten2_has_no_japanese_request():
    # E3. 0.9.7 wants upstream phonemes for Japanese, so it is not offered.
    with pytest.raises(ValueError) as raised:
        _payload("kitten_tts_2_mini_f32", JAPANESE, language="ja")
    assert "kitten_tts_2_mini_f32" in str(raised.value)
    assert "ja" in str(raised.value)


def test_pocket_tts_greek_sends_its_only_voice():
    # E4. A 0.9.7 server answers 500 without a session voice (smoke
    # pocket_greek_novoice).
    payload = _payload(
        "pocket_tts_greek_q8_0", "Άνοιξε το γράμμα αργά, φοβούμενη τι μπορεί να έλεγε."
    )
    assert payload["voice"] == "eleni"


def test_kitten08_payload_is_unchanged():
    # E5. Mini 0.8 keeps its own request; only the catalogue's default voice
    # moved to Leo.
    assert _payload("kitten_tts_mini_0_8_orig", language="en") == {
        "model": "kitten_tts_mini_0_8_orig",
        "input": "She opened the letter slowly.",
        "response_format": "wav",
        "language": "en",
        "options": {"text_chunk_size": 400},
    }
    assert _payload("kitten_tts_mini_0_8_orig", language="en", speaker="Bella")["voice"] == "Bella"


def test_moss_voicegen_refuses_the_seed_that_means_random():
    # E6. audio.cpp reads -1 as a random seed.
    with pytest.raises(ValueError) as raised:
        _payload("moss_voicegen_bf16_codec_f16_decode", audio_cpp_seed=4294967295)
    assert "random" in str(raised.value)
    assert (
        _payload("moss_voicegen_bf16_codec_f16_decode", audio_cpp_seed=4294967294)["options"][
            "seed"
        ]
        == -2
    )
    assert _payload("moss_voicegen_bf16_codec_f16_decode", audio_cpp_seed=7)["options"]["seed"] == 7


def test_kale_tts_segments_stay_inside_its_phoneme_budget():
    # E7.
    from pandrator.logic.audio_cpp_segmentation import narration_character_policy

    assert narration_character_policy("kale_tts")[0] == 300
