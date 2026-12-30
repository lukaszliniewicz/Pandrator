import unittest

from pandrator.logic import tts_handler, tts_provider_profiles
from pandrator.logic.audio_cpp_parameters import validate_model_options
from pandrator.web.plans.generation_audio_identity import _material_settings


class AudioCppParameterTests(unittest.TestCase):
    def test_every_static_model_has_scalar_request_parameters(self):
        self.assertGreaterEqual(len(tts_provider_profiles.AUDIO_CPP_MODEL_CATALOG), 119)
        for model in tts_provider_profiles.AUDIO_CPP_MODEL_CATALOG:
            with self.subTest(model=model["id"]):
                parameters = model["request_parameters"]
                self.assertIsInstance(parameters, dict)
                self.assertNotIn("reference_text", parameters)
                self.assertNotIn("voice_id", parameters)
                for descriptor in parameters.values():
                    self.assertIn(descriptor["type"], {"integer", "number", "boolean", "string"})

    def test_selected_model_settings_are_authoritative_and_isolated(self):
        endpoint = {"model_catalog": tts_provider_profiles.AUDIO_CPP_MODEL_CATALOG}
        model = "qwen3_tts_1_7b_base_q8_0"
        payload = tts_handler._build_audio_cpp_audio_payload(
            "Hello",
            {
                "model": model,
                "audio_cpp_model_settings": {
                    model: {"temperature": 0.8, "max_tokens": None},
                    "voxcpm2_q8_0": {"temperature": 0.1},
                },
                "audio_cpp_options": {"top_p": 0.1},
                "audio_cpp_temperature": 0.2,
                "temperature": 0.3,
                "seed": 99,
                "speed": 1.4,
            },
            endpoint,
        )

        self.assertEqual({"temperature": 0.8, "text_chunk_size": 8192}, payload["options"])
        self.assertNotIn("top_p", payload["options"])
        self.assertNotIn("seed", payload["options"])
        self.assertNotIn("speed", payload)

    def test_breeze_omits_neutral_legacy_speed_and_preserves_design_request(self):
        for speed_settings in (
            {},
            {"speed": None},
            {"speed": 1},
            # The speed set for every service is left out, whatever it says.
            {"speed": 1.2},
            {"audio_cpp_speed": 1.0},
            {"audio_cpp_options": {"speed": 1}},
            {"audio_cpp_options": {"speed": None}},
            {"options": {"speed": 1.0}},
            {"speed": 1, "audio_cpp_options": {"speed": 1, "top_p": 0.8}},
        ):
            with self.subTest(speed_settings=speed_settings):
                payload = tts_handler._build_audio_cpp_audio_payload(
                    "Hello",
                    {
                        "model": "breeze_tts_2_q8_0",
                        "voice": "",
                        "language": "en",
                        "generation_prompt": "Warm baritone with a Scottish accent.",
                        "audio_cpp_seed": 123,
                        **speed_settings,
                    },
                    {},
                )
                self.assertNotIn("speed", payload)
                self.assertNotIn("speed", payload.get("options", {}))
                self.assertNotIn("voice", payload)
                self.assertNotIn("voice_ref", payload)
                self.assertEqual("Hello", payload["input"])
                self.assertEqual("Warm baritone with a Scottish accent.", payload["instructions"])
                self.assertEqual(123, payload["seed"])
                audio_cpp_options = speed_settings.get("audio_cpp_options")
                if isinstance(audio_cpp_options, dict) and "top_p" in audio_cpp_options:
                    self.assertEqual(0.8, payload["options"]["top_p"])

    def test_breeze_rejects_non_neutral_legacy_speed_locally(self):
        for speed_settings in (
            {"audio_cpp_speed": 0.8},
            {"audio_cpp_options": {"speed": 1.2}},
            {"options": {"speed": 0.8}},
            {"speed": 1, "audio_cpp_options": {"speed": 1.2}},
            {"audio_cpp_options": {"speed": "1"}},
        ):
            with self.subTest(speed_settings=speed_settings):
                with self.assertRaisesRegex(ValueError, "Breeze speed is unsupported"):
                    tts_handler._build_audio_cpp_audio_payload(
                        "Hello", {"model": "breeze_tts_2_q8_0", **speed_settings}, {}
                    )

    def test_breeze_selected_model_options_still_reject_speed(self):
        model = "breeze_tts_2_q8_0"
        with self.assertRaisesRegex(ValueError, "Unknown.*speed"):
            tts_handler._build_audio_cpp_audio_payload(
                "Hello",
                {"model": model, "audio_cpp_model_settings": {model: {"speed": 1}}},
                {},
            )

    def test_selected_request_representatives_build_for_each_catalog_model(self):
        representative = {
            "qwen3_tts": {"max_tokens": 1},
            "fish_audio_s2": {"text_chunk_mode": "word_budget"},
            "auk": {"duration_sec": 1.0},
            "voxcpm2": {"min_tokens": 0},
            "magpie_tts": {"text_chunk_mode": "tag_aware"},
            "chatterbox": {"do_sample": True},
            "omnivoice": {"speed": 1},
            "pocket_tts": {"max_steps": 0},
            "fireredtts3": {"stop_threshold": 0.5},
            "breeze_tts": {"top_p": 1},
        }
        endpoint = {"model_catalog": tts_provider_profiles.AUDIO_CPP_MODEL_CATALOG}
        for model in tts_provider_profiles.AUDIO_CPP_MODEL_CATALOG:
            with self.subTest(model=model["id"]):
                settings = {
                    "model": model["id"],
                    "audio_cpp_model_settings": {
                        model["id"]: representative.get(model["family"], {})
                    },
                }
                if (
                    model["family"] == "auk"
                    or model["voice_mode"] == "design"
                    or "fireredtts3_instruct" in model["id"]
                ):
                    settings["generation_prompt"] = "Warm and clear."
                if model["family"] in {"index_tts2", "xtts_v2", "vibevoice"}:
                    settings["audio_cpp_voice_ref"] = {
                        "type": "base64",
                        "data": "data:audio/wav;base64,ZmFrZQ==",
                    }
                payload = tts_handler._build_audio_cpp_audio_payload("Hello", settings, endpoint)
                for key, expected in representative.get(model["family"], {}).items():
                    self.assertEqual(expected, payload.get("options", {}).get(key))

    def test_selected_values_validate_types_bounds_and_unknown_keys(self):
        with self.assertRaisesRegex(ValueError, "boolean"):
            validate_model_options("qwen3_tts", {"do_sample": 1})
        with self.assertRaisesRegex(ValueError, "greater than"):
            validate_model_options("fish_audio_s2", {"temperature": 0})
        with self.assertRaisesRegex(ValueError, "Unknown"):
            validate_model_options("qwen3_tts", {"reference_text": "stale"})
        self.assertEqual(
            {"text_chunk_mode": "word_budget"},
            validate_model_options("fish_audio_s2", {"text_chunk_mode": "word_budget"}),
        )

    def test_numeric_wire_limits_reject_overflow_without_rounding(self):
        for value in (9007199254740993, 10**400):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "at most"):
                validate_model_options("qwen3_tts", {"max_tokens": value})
        self.assertEqual(
            {"max_tokens": 2**53 - 1},
            validate_model_options("qwen3_tts", {"max_tokens": 2**53 - 1}),
        )
        with self.assertRaisesRegex(ValueError, "finite"):
            validate_model_options("qwen3_tts", {"temperature": 10**400})

    def test_legacy_wire_aliases_are_fixed(self):
        omni = tts_handler._build_audio_cpp_audio_payload(
            "Hello", {"model": "omnivoice_q8_0", "speed": 1.2}, {}
        )
        self.assertEqual(1.2, omni["options"]["speed"])
        self.assertNotIn("speed", omni)

        magpie = tts_handler._build_audio_cpp_audio_payload(
            "Hello", {"model": "magpie_tts_q8_0", "voice": "Aria"}, {}
        )
        self.assertEqual("Aria", magpie["options"]["voice_id"])
        self.assertNotIn("voice", magpie)

        pocket = tts_handler._build_audio_cpp_audio_payload(
            "Hello",
            {
                "model": "pocket_tts_english_q8_0",
                "audio_cpp_reference_text": "Reviewed words.",
            },
            {},
        )
        self.assertEqual("Reviewed words.", pocket["options"]["voice_clone_text"])
        self.assertNotIn("reference_text", pocket)

    def test_preview_seed_overrides_inherited_selected_model_map(self):
        model = "magpie_tts_q8_0"
        payload = tts_handler._build_audio_cpp_audio_payload(
            "Hello",
            {
                "model": model,
                "audio_cpp_model_settings": {model: {"seed": 3}},
                "preview_service_id": "audio_cpp",
                "_preview_seed_explicit": True,
                "audio_cpp_seed": 2**53 - 1,
            },
            {},
        )
        self.assertEqual(2**53 - 1, payload["options"]["seed"])

    def test_identity_keeps_only_selected_canonical_model_settings(self):
        model = "qwen3_tts_1_7b_base_q8_0"
        first = _material_settings(
            {
                "tts": {
                    "service": "audio_cpp",
                    "model": model,
                    "audio_cpp_model_settings": {
                        model: {"temperature": 0.8},
                        "voxcpm2_q8_0": {"temperature": 0.1},
                    },
                    "audio_cpp_temperature": 0.2,
                    "audio_cpp_options": {"top_p": 0.1},
                    "speed": 1.4,
                }
            }
        )
        second = _material_settings(
            {
                "tts": {
                    "service": "audio_cpp",
                    "model": model,
                    "audio_cpp_model_settings": {
                        model: {"temperature": 0.8},
                        "voxcpm2_q8_0": {"temperature": 0.9},
                    },
                    "audio_cpp_temperature": 0.7,
                    "audio_cpp_options": {"top_p": 0.9},
                    "speed": 1.8,
                }
            }
        )
        self.assertEqual(first, second)
        self.assertEqual(
            {model: {"temperature": 0.8}},
            first["audio_cpp_model_settings"],
        )

    def test_empty_selected_model_options_suppress_legacy_identity_settings(self):
        model = "qwen3_tts_1_7b_base_q8_0"
        identities = []
        for temperature in (0.2, 0.9):
            identities.append(
                _material_settings(
                    {
                        "tts": {
                            "service": "audio_cpp",
                            "model": model,
                            "audio_cpp_model_settings": {model: {}},
                            "audio_cpp_temperature": temperature,
                            "audio_cpp_options": {"top_p": temperature},
                        }
                    }
                )
            )
        self.assertEqual(identities[0], identities[1])
        self.assertEqual({model: {}}, identities[0]["audio_cpp_model_settings"])
