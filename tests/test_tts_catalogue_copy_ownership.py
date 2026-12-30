"""Catalogue copies preserve values while isolating mutable ownership."""

from copy import deepcopy
from datetime import date

import pytest

from pandrator.logic import tts_service_catalogue as catalogue


class FixedDate(date):
    @classmethod
    def today(cls):
        return cls(2026, 10, 7)


@pytest.fixture
def native_constants(monkeypatch):
    models = [
        {
            "id": "qwen3_tts_1_7b_base_q8_0",
            "family": "qwen3_tts",
            "voice_mode": "cloning",
            "nested": {"values": ["default"]},
        },
        {
            "id": "breeze_tts_2_q8_0",
            "family": "breeze_tts",
            "voice_mode": "optional_cloning",
            "nested": {"values": ["breeze"]},
        },
    ]
    modes = {row["id"]: row["voice_mode"] for row in models}
    monkeypatch.setattr(catalogue, "AUDIO_CPP_MODEL_CATALOG", models)
    monkeypatch.setattr(catalogue, "AUDIO_CPP_MODEL_VOICE_MODES", modes)
    monkeypatch.setattr(catalogue, "date", FixedDate)
    return models, modes


def configured_native_settings():
    return {
        "provider_configs": [
            {
                "id": "audio_cpp",
                "api_base": "http://native.invalid:8060",
                "adapter": "audio_cpp",
                "models": ["fixture_native"],
                "default_model": "fixture_native",
                "model_catalog": [
                    {
                        "id": "fixture_native",
                        "family": "breeze_tts",
                        "voice_mode": "optional_cloning",
                        "nested": {"values": ["configured"]},
                    }
                ],
                "model_voice_modes": {"fixture_native": "optional_cloning"},
                "voices": ["fixture_voice"],
                "voice_catalogues": {"fixture_native": ["fixture_voice"]},
                "voice_metadata": {"fixture_voice": {"profile": {"tags": ["baseline"]}}},
                "request_defaults": {"sampling": {"seed": [1, 2]}},
            }
        ]
    }


def test_default_factory_owns_native_globals_and_other_nested_defaults(native_constants):
    models, modes = native_constants
    original_models, original_modes = deepcopy(models), deepcopy(modes)
    original_prices = deepcopy(catalogue.DEFAULT_TTS_PRICING)
    first = {record["id"]: record for record in catalogue._default_service_configs()}
    second = {record["id"]: record for record in catalogue._default_service_configs()}
    expected = deepcopy(second)
    first["audio_cpp"]["model_catalog"][0]["nested"]["values"].append("changed")
    first["audio_cpp"]["model_voice_modes"][models[0]["id"]] = "changed"
    first["openai"]["pricing"]["tts-1"]["input_cost_per_million_characters"] = -1
    first["kokoro"]["voices"].append("changed")
    assert models == original_models
    assert modes == original_modes
    assert catalogue.DEFAULT_TTS_PRICING == original_prices
    assert second == expected
    assert {record["id"]: record for record in catalogue._default_service_configs()} == expected


@pytest.mark.parametrize("use_cache", [False, True])
def test_public_catalogues_and_selected_records_isolate_inputs_and_cache(
    native_constants, use_cache
):
    models, modes = native_constants
    globals_before = deepcopy((models, modes))
    settings = configured_native_settings()
    inputs_before = deepcopy(settings)
    request_cache = {} if use_cache else None
    public = catalogue.get_service_configs(settings, request_cache)
    selected = catalogue.get_service_config(settings, "audio_cpp", request_cache)
    baseline = deepcopy(selected)
    cached_before = deepcopy(request_cache)
    native = next(record for record in public if record["id"] == "audio_cpp")
    native["model_catalog"][0]["nested"]["values"].append("public response")
    next(iter(native["voice_catalogues"].values())).append("public response")
    selected["request_defaults"]["sampling"]["seed"].append(99)
    selected["model_voice_modes"][models[0]["id"]] = "changed"
    fresh = catalogue.get_service_config(settings, "audio_cpp", request_cache)
    assert fresh == baseline
    assert (
        next(
            record
            for record in catalogue.get_service_configs(settings, request_cache)
            if record["id"] == "audio_cpp"
        )
        == baseline
    )
    assert settings == inputs_before
    assert request_cache == cached_before
    assert (models, modes) == globals_before
    settings["provider_configs"][0]["model_catalog"][0]["nested"]["values"].append("caller")
    assert fresh == baseline


@pytest.mark.parametrize("replacement", [[], {}, [{"nested": ["new"]}], {"nested": ["new"]}])
def test_stored_model_catalog_is_ignored_and_base_catalog_stays_owned(replacement):
    base = {
        "id": "audio_cpp",
        "model_catalog": [{"nested": ["old"]}],
        "settings": {"nested": ["keep"]},
        "models": ["old"],
    }
    raw = {"model_catalog": deepcopy(replacement)}
    base_before, raw_before = deepcopy(base), deepcopy(raw)
    merged = catalogue._merge_service_config(base, raw)
    assert merged["model_catalog"] == base_before["model_catalog"]
    merged["model_catalog"].append({"nested": ["response"]})
    merged["settings"]["nested"].append("response")
    assert base == base_before
    assert raw == raw_before


@pytest.mark.parametrize(
    "raw",
    [
        {},
        {"model_catalog": None},
        {"model_catalog": "wrong"},
        {"model_catalog": 7},
        {"model_catalog": ()},
    ],
)
def test_merge_wrong_type_or_absent_model_catalog_retains_owned_base(raw):
    base = {"id": "audio_cpp", "model_catalog": [{"nested": ["old"]}], "models": ["old"]}
    expected = deepcopy(base)
    merged = catalogue._merge_service_config(base, raw)
    assert merged["model_catalog"] == expected["model_catalog"]
    merged["model_catalog"][0]["nested"].append("response")
    assert base == expected


def test_fresh_request_catalogues_keep_date_derived_pricing_fresh(monkeypatch):
    class MovingDate(date):
        current = date(2026, 12, 31)

        @classmethod
        def today(cls):
            return cls.current

    monkeypatch.setattr(catalogue, "date", MovingDate)
    first_cache = {}
    promotional = catalogue.get_service_config({}, "gemini", first_cache)
    MovingDate.current = date(2027, 1, 1)
    regular = catalogue.get_service_config({}, "gemini", {})
    assert promotional["pricing"]["gemini-3.8-flash-tts"]["input_cost_per_million_tokens"] == 0.5
    assert regular["pricing"]["gemini-3.8-flash-tts"]["input_cost_per_million_tokens"] == 1.0
    assert catalogue.get_service_config({}, "gemini", first_cache) == promotional


def test_release_price_snapshots_cover_published_launch_and_regular_prices():
    eleven = catalogue._tts_release_pricing_snapshots("elevenlabs")
    assert {"input_cost_per_million_characters": 22.0} in [
        snapshot["eleven_v4"] for snapshot in eleven
    ]
    assert {"input_cost_per_million_characters": 80.0} in [
        snapshot["eleven_v4"] for snapshot in eleven
    ]
    gemini = catalogue._tts_release_pricing_snapshots("gemini")
    assert {
        "input_cost_per_million_tokens": 0.50,
        "output_cost_per_million_audio_tokens": 9.0,
        "audio_tokens_per_second": 25.0,
    } in [snapshot["gemini-3.8-flash-tts"] for snapshot in gemini]
    assert {
        "input_cost_per_million_tokens": 1.0,
        "output_cost_per_million_audio_tokens": 18.0,
        "audio_tokens_per_second": 25.0,
    } in [snapshot["gemini-3.8-flash-tts"] for snapshot in gemini]


def test_storing_prices_uses_the_same_rule_as_reading_them():
    record = {
        "id": "elevenlabs",
        "pricing": {
            "eleven_v4": {"input_cost_per_million_characters": 22.0},
            "eleven_v3": {"input_cost_per_million_characters": 80.0},
            "eleven_v4_turbo": {
                "input_cost_per_million_characters": 40.0,
                "own_price": True,
            },
            "eleven_own_unmarked": {"input_cost_per_million_characters": 5.5},
            "eleven_own_marked": {
                "input_cost_per_million_characters": 6.25,
                "own_price": True,
            },
        },
    }
    catalogue.strip_stored_tts_service_fields(record)
    expected = {
        "eleven_v4_turbo": {
            "input_cost_per_million_characters": 40.0,
            "own_price": True,
        },
        "eleven_own_unmarked": {
            "input_cost_per_million_characters": 5.5,
            "own_price": True,
        },
        "eleven_own_marked": {
            "input_cost_per_million_characters": 6.25,
            "own_price": True,
        },
    }
    assert record["pricing"] == expected
    merged = catalogue.get_service_config(
        {"provider_configs": [{"id": "elevenlabs", "pricing": expected}]},
        "elevenlabs",
    )
    assert merged is not None
    assert merged["pricing"]["eleven_v4_turbo"] == expected["eleven_v4_turbo"]
    assert merged["pricing"]["eleven_own_unmarked"] == expected["eleven_own_unmarked"]
    assert merged["pricing"]["eleven_v4"]["input_cost_per_million_characters"] == 80.0


def test_stored_rows_of_018_and_021_heal_to_the_current_catalogue(monkeypatch):
    fresh = {service["id"]: service for service in catalogue.get_service_configs({})}
    eleven_saved = {
        "id": "elevenlabs",
        "api_key": "sk-eleven-own",
        "models": ["eleven_v3", "eleven_hand_typed"],
        "default_model": "eleven_hand_typed",
        "default_voice": "own_voice",
        "pricing": {
            "eleven_v4": {"input_cost_per_million_characters": 22.0},
            "eleven_v3": {"input_cost_per_million_characters": 80.0},
            "eleven_hand_typed": {"input_cost_per_million_characters": 5.0},
        },
        "model_catalog": [{"id": "eleven_old_only"}],
        "voice_catalogues": {"eleven_v3": ["old-voice"]},
        "voice_metadata": {"old:voice": {"id": "voice"}},
        "expressive_capabilities": {"eleven_old_only": {"instructions": "field"}},
        "generation_prompt_models": ["eleven_old_only"],
        "model_voice_modes": {"eleven_old_only": "prebuilt"},
    }
    eleven = catalogue.get_service_config({"provider_configs": [eleven_saved]}, "elevenlabs")
    assert eleven is not None
    assert all(model in eleven["models"] for model in fresh["elevenlabs"]["models"])
    assert "eleven_hand_typed" in eleven["models"]
    assert eleven["default_model"] == "eleven_hand_typed"
    assert eleven["default_voice"] == "own_voice"
    assert eleven["api_key"] == "sk-eleven-own"
    assert eleven["pricing"]["eleven_v4"] == {"input_cost_per_million_characters": 80.0}
    assert eleven["pricing"]["eleven_hand_typed"] == {
        "input_cost_per_million_characters": 5.0,
        "own_price": True,
    }
    assert eleven.get("model_catalog") == fresh["elevenlabs"].get("model_catalog")
    assert eleven.get("voice_catalogues") == fresh["elevenlabs"].get("voice_catalogues")
    assert eleven.get("voice_metadata") == fresh["elevenlabs"].get("voice_metadata")

    marked = catalogue.get_service_config(
        {
            "provider_configs": [
                {
                    "id": "elevenlabs",
                    "pricing": {
                        "eleven_v4": {
                            "input_cost_per_million_characters": 22.0,
                            "own_price": True,
                        }
                    },
                }
            ]
        },
        "elevenlabs",
    )
    assert marked is not None
    assert marked["pricing"]["eleven_v4"]["input_cost_per_million_characters"] == 22.0
    assert marked["pricing"]["eleven_v4"]["own_price"] is True

    class AfterLaunch(date):
        @classmethod
        def today(cls):
            return cls(2027, 1, 1)

    monkeypatch.setattr(catalogue, "date", AfterLaunch)
    gemini_saved = {
        "id": "gemini",
        "api_key": "sk-gemini-own",
        "models": ["gemini-3.1-flash-tts-preview", "gemini-saved-extra"],
        "default_model": "gemini-3.1-flash-tts-preview",
        "pricing": {
            "gemini-3.8-flash-tts": {
                "input_cost_per_million_tokens": 0.50,
                "output_cost_per_million_audio_tokens": 9.0,
                "audio_tokens_per_second": 25.0,
            },
            "gemini-3.8-flash-lite-tts": {
                "input_cost_per_million_tokens": 0.50,
                "output_cost_per_million_audio_tokens": 6.0,
                "audio_tokens_per_second": 25.0,
            },
            "gemini-custom-priced": {"input_cost_per_million_tokens": 3.5},
        },
        "model_catalog": [{"id": "gemini-saved-extra", "label": "Old"}],
        "voice_catalogues": {"gemini-saved-extra": ["old-voice"]},
        "voice_metadata": {"old:voice": {"id": "voice"}},
    }
    gemini = catalogue.get_service_config({"provider_configs": [gemini_saved]}, "gemini")
    assert gemini is not None
    assert all(model in gemini["models"] for model in fresh["gemini"]["models"])
    assert "gemini-saved-extra" in gemini["models"]
    assert gemini["default_model"] == "gemini-3.1-flash-tts-preview"
    assert gemini["api_key"] == "sk-gemini-own"
    assert gemini["pricing"]["gemini-3.8-flash-tts"] == {
        "input_cost_per_million_tokens": 1.0,
        "output_cost_per_million_audio_tokens": 18.0,
        "audio_tokens_per_second": 25.0,
    }
    assert gemini["pricing"]["gemini-custom-priced"] == {
        "input_cost_per_million_tokens": 3.5,
        "own_price": True,
    }
    assert gemini.get("model_catalog") == fresh["gemini"].get("model_catalog")

    audio_saved = {
        "id": "audio_cpp",
        "adapter": "audio_cpp",
        "api_key": "sk-audio-own",
        "models": ["hand_typed_model"],
        "default_model": "hand_typed_model",
        "model_catalog": [{"id": "hand_typed_model", "nested": {"saved": True}}],
        "voice_catalogues": {"hand_typed_model": ["old-voice"]},
        "voice_metadata": {"old:voice": {"id": "voice"}},
        "model_voice_modes": {"hand_typed_model": "prebuilt"},
    }
    audio = catalogue.get_service_config({"provider_configs": [audio_saved]}, "audio_cpp")
    assert audio is not None
    # What it offers is what is installed beside it, so its own list stands.
    assert audio["models"] == ["hand_typed_model"]
    assert audio["default_model"] == "hand_typed_model"
    assert audio["api_key"] == "sk-audio-own"
    assert audio["model_catalog"] == fresh["audio_cpp"]["model_catalog"]
    assert audio["voice_catalogues"] == fresh["audio_cpp"]["voice_catalogues"]
    assert audio["voice_metadata"] == fresh["audio_cpp"]["voice_metadata"]
    assert audio["model_voice_modes"] == fresh["audio_cpp"]["model_voice_modes"]
