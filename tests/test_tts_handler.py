import base64
import io
import json
import subprocess
import sys
import tempfile
import threading
import unittest
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import pytest
import requests

from pandrator.logic import (
    audio_cpp_execution,
    tts_handler,
    tts_provider_profiles,
    tts_service_catalogue,
)
from pandrator.logic.tts_retry import TtsRetryGate


def test_configuration_catalogue_and_compiler_import_without_provider_execution():
    script = """
import sys
from typing import get_type_hints
from pandrator.logic import tts_service_catalogue as catalogue
for name in ('pandrator.logic.tts_handler', 'pandrator.logic.speech_performance',
             'pandrator.logic.kobold_qwen_http', 'pandrator.logic.audio_cpp_speech_payload',
             'requests', 'pydub'):
    assert name not in sys.modules, name
services = catalogue.get_service_configs({})
assert services and all('expressive_capabilities' in service for service in services)
assert get_type_hints(catalogue._dedupe_ordered)
from pandrator.logic import speech_performance as compiler
compiled = compiler.compile_performance(
    'Fixture text', {'service': 'openai', 'model': 'gpt-4o-mini-tts'}
)
assert compiled.transcript == 'Fixture text'
from pandrator.logic.tts_language_preflight import resolve_tts_language_support
for settings, endpoint, expected_model in (
    ({'service': 'Silero'}, {'id': 'silero', 'provider': 'silero'}, catalogue.SILERO_DEFAULT_MODEL),
    ({'service': 'ElevenLabs'}, {'id': 'elevenlabs', 'provider': 'elevenlabs'}, catalogue.ELEVENLABS_TTS_DEFAULT_MODEL),
    ({'service': 'missing-service', 'provider_configs': [
        {'id': 'z-fixture', 'base_url': 'https://fixture.invalid/z', 'models': ['z-model'], 'default_model': 'z-model'},
        {'id': 'a-fixture', 'base_url': 'https://fixture.invalid/a', 'models': ['a-model'], 'default_model': 'a-model'},
    ]}, None, 'a-model'),
):
    support = resolve_tts_language_support(settings, endpoint=endpoint)
    assert support['model_id'] == expected_model, support
for name in ('pandrator.logic.tts_handler', 'pandrator.logic.kobold_qwen_http',
             'pandrator.logic.audio_cpp_speech_payload', 'requests', 'pydub'):
    assert name not in sys.modules, name
from pandrator.logic import tts_handler as handler, speech_capabilities
from pandrator.logic import elevenlabs_speech_contracts as eleven, kobold_qwen_http as http
from pandrator.logic import audio_cpp_model_metadata as metadata, audio_cpp_speech_payload as payload
assert payload._audio_cpp_model_metadata is metadata._audio_cpp_model_metadata
assert payload.ModelCatalog is metadata.ModelCatalog
for name in ('get_service_config', 'get_service_configs', 'get_first_class_service_name',
             '_service_config_cache_key', '_default_service_configs', '_infer_audio_provider',
             '_audio_cpp_model_metadata', '_default_tts_pricing', '_dedupe_ordered',
             'resolve_openai_audio_endpoint', '_parse_openai_audio_endpoints',
             '_provider_for_tts_service', '_service_audio_endpoint', '_endpoint_string_list'):
    assert getattr(handler, name) is getattr(catalogue, name), name
assert handler._validated_elevenlabs_voice_settings is eleven._validated_elevenlabs_voice_settings
assert compiler.decorate_service_capabilities is speech_capabilities.decorate_service_capabilities
assert handler.KOBOLD_QWEN_API_BASE_URL is http.KOBOLD_QWEN_API_BASE_URL is catalogue.KOBOLD_QWEN_API_BASE_URL
assert handler.GEMINI_TTS_MODELS is catalogue.GEMINI_TTS_MODELS
handler.GEMINI_TTS_MODELS.append('in-place-fixture-model')
gemini = catalogue.get_service_config({}, 'gemini')
assert 'in-place-fixture-model' in gemini['models']
"""
    subprocess.run([sys.executable, "-c", script], check=True, timeout=30)


class TTSHandlerTests(unittest.TestCase):
    def setUp(self):
        super().setUp()
        retry_clock = [0.0]

        def advance_gate_wait(delay, cancel_event=None):
            if cancel_event is not None and cancel_event.is_set():
                return False
            retry_clock[0] += delay
            return True

        retry_gate = TtsRetryGate(
            clock=lambda: retry_clock[0],
            waiter=advance_gate_wait,
        )
        retry_gate_patch = patch.object(tts_handler, "_TTS_RETRY_GATE", retry_gate)
        retry_gate_patch.start()
        self.addCleanup(retry_gate_patch.stop)
        lock_dir = tempfile.TemporaryDirectory(prefix="pandrator-tts-test-lock-")
        self.addCleanup(lock_dir.cleanup)
        lock_patch = patch.object(
            audio_cpp_execution,
            "_lock_path",
            return_value=Path(lock_dir.name) / "audio-cpp.lock",
        )
        lock_patch.start()
        self.addCleanup(lock_patch.stop)

    def test_local_tts_cancellation_interrupts_native_lock_wait(self):
        from pandrator.logic.cancellable_process import ProcessCancelled

        held = threading.Event()
        release = threading.Event()
        cancel = threading.Event()

        def native_work():
            with audio_cpp_execution.local_audio_cpp_lock():
                held.set()
                release.wait(timeout=5)

        with ThreadPoolExecutor(max_workers=2) as pool:
            owner = pool.submit(native_work)
            self.assertTrue(held.wait(timeout=2))
            try:
                with patch.object(tts_handler.requests, "post") as request:
                    waiting = pool.submit(
                        tts_handler.text_to_audio, "Test.", {"service": "audio_cpp"},
                        cancel_event=cancel,
                    )
                    cancel.set()
                    with self.assertRaises(ProcessCancelled):
                        waiting.result(timeout=2)
                    request.assert_not_called()
            finally:
                release.set()
                owner.result(timeout=2)

    def test_litellm_speech_lazy_import_is_atomic_across_worker_threads(self):
        sentinel = object()
        started = threading.Event()
        release = threading.Event()
        import_calls = 0

        def slow_import():
            nonlocal import_calls
            import_calls += 1
            started.set()
            self.assertTrue(release.wait(timeout=1))
            return sentinel

        original_state = (
            tts_handler._litellm_speech,
            tts_handler._litellm_speech_import_attempted,
            tts_handler._litellm_speech_import_error,
        )
        try:
            tts_handler._litellm_speech = None
            tts_handler._litellm_speech_import_attempted = False
            tts_handler._litellm_speech_import_error = None
            with (
                patch(
                    "pandrator.logic.tts_handler._import_litellm_speech_client",
                    side_effect=slow_import,
                ),
                ThreadPoolExecutor(max_workers=8) as executor,
            ):
                first = executor.submit(tts_handler._get_litellm_speech_client)
                self.assertTrue(started.wait(timeout=1))
                remaining = [
                    executor.submit(tts_handler._get_litellm_speech_client)
                    for _index in range(7)
                ]
                release.set()
                results = [
                    first.result(),
                    *(future.result() for future in remaining),
                ]
        finally:
            (
                tts_handler._litellm_speech,
                tts_handler._litellm_speech_import_attempted,
                tts_handler._litellm_speech_import_error,
            ) = original_state

        self.assertEqual(1, import_calls)
        self.assertTrue(all(result is sentinel for result in results))

    def test_commercial_tts_cost_estimate_uses_model_units_and_actual_duration(self):
        usage = tts_handler.estimate_tts_usage(
            "A" * 400,
            2_000,
            {"service": "OpenAI", "model": "gpt-4o-mini-tts"},
        )

        assert usage is not None
        self.assertTrue(usage["commercial"])
        self.assertTrue(usage["estimated"])
        self.assertEqual(100, usage["input_tokens"])
        self.assertEqual(42, usage["output_audio_tokens"])
        cost = usage["cost_usd"]
        assert isinstance(cost, (int, float))
        self.assertAlmostEqual(0.000564, cost)

    def test_gemini_and_vertex_price_aliases_reuse_existing_model_rates(self):
        cases = (
            (tts_handler.GEMINI_SERVICE, "gemini-2.5-flash-tts"),
            (tts_handler.GEMINI_SERVICE, "gemini-2.5-flash-preview-tts"),
            (tts_handler.VERTEX_SERVICE, "gemini-2.5-flash-tts"),
            (tts_handler.VERTEX_SERVICE, "gemini-2.5-flash-preview-tts"),
        )
        costs = []
        for service, model in cases:
            usage = tts_handler.estimate_tts_usage(
                "A" * 400,
                2_000,
                {"service": service, "model": model},
            )
            assert usage is not None
            cost = usage["cost_usd"]
            assert isinstance(cost, (int, float))
            costs.append(cost)

        self.assertEqual([0.00055] * len(cases), costs)

    def test_local_tts_does_not_create_a_commercial_cost_estimate(self):
        self.assertIsNone(
            tts_handler.estimate_tts_usage(
                "Local speech",
                1_000,
                {"service": "Kokoro", "model": "gpt-4o-mini-tts"},
            )
        )

    def test_azure_openai_profile_uses_api_key_header_and_manual_deployment_directly(
        self,
    ):
        settings = {
            "service": tts_handler.OPENAI_COMPAT_SERVICE,
            "openai_audio_endpoint": "azure-openai-v1",
            "xtts_model": "my-tts-deployment",
            "speaker": "alloy",
            "provider_configs": [
                {
                    "id": "azure-openai-v1",
                    "name": "Azure OpenAI (v1 TTS)",
                    "provider": "openai",
                    "api_base": "https://example-resource.openai.azure.com",
                    "adapter": "openai_compatible",
                    "speech_path": "/openai/v1/audio/speech?api-version=preview",
                    "auth_mode": "api-key",
                    "direct_http": True,
                    "api_key": "azure-secret",
                    "models": ["my-tts-deployment"],
                    "default_model": "my-tts-deployment",
                }
            ],
        }
        with (
            patch("pandrator.logic.tts_handler._request_litellm_audio") as litellm,
            patch("pandrator.logic.tts_handler.requests.post") as post,
        ):
            post.return_value.status_code = 200
            tts_handler._request_openai_compatible_audio("Hello", settings)

        litellm.assert_not_called()
        self.assertEqual(
            "https://example-resource.openai.azure.com/openai/v1/audio/speech?api-version=preview",
            post.call_args.args[0],
        )
        self.assertEqual({"api-key": "azure-secret"}, post.call_args.kwargs["headers"])
        self.assertEqual("my-tts-deployment", post.call_args.kwargs["json"]["model"])

    def test_azure_speech_native_adapter_posts_escaped_ssml_with_subscription_key(
        self,
    ):
        settings = {
            "service": tts_handler.OPENAI_COMPAT_SERVICE,
            "openai_audio_endpoint": "azure-speech-mai-voice-2",
            "model": "MAI-Voice-2",
            "voice": "en-US-Ethan:MAI-Voice-2",
            "speed": 1.25,
            "azure_speech_style": "excited",
            "azure_speech_style_degree": 1.2,
            "generation_prompt": "must never enter Azure SSML",
            "provider_configs": [
                {
                    "id": "azure-speech-mai-voice-2",
                    "name": "Azure Speech · MAI Voice 2",
                    "provider": "azure",
                    "api_base": "https://eastus.tts.speech.microsoft.com",
                    "adapter": "azure_speech",
                    "profile_id": "azure-speech-mai-voice-2",
                    "speech_path": "/cognitiveservices/v1",
                    "auth_mode": "subscription-key",
                    "direct_http": True,
                    "credential_required": True,
                    "api_key": "azure-secret",
                    "api_key_env": "AZURE_SPEECH_KEY",
                    "models": ["MAI-Voice-2", "MAI-Voice-2-Flash"],
                    "default_model": "MAI-Voice-2",
                    "voices": ["en-US-Ethan:MAI-Voice-2"],
                    "default_voice": "en-US-Ethan:MAI-Voice-2",
                    "voice_catalogues": {"MAI-Voice-2": ["en-US-Ethan:MAI-Voice-2"]},
                }
            ],
        }
        response = Mock(status_code=200)

        provider = tts_handler.get_service_config(settings, "azure-speech-mai-voice-2")
        self.assertIsNotNone(provider)
        assert provider is not None
        self.assertIs(provider["credential_required"], True)

        with patch("pandrator.logic.tts_handler.requests.post", return_value=response) as post:
            actual = tts_handler._request_openai_compatible_audio('A & <tag> "quoted"', settings)

        self.assertIs(actual, response)
        self.assertEqual(
            "https://eastus.tts.speech.microsoft.com/cognitiveservices/v1",
            post.call_args.args[0],
        )
        self.assertEqual(
            {
                "Content-Type": "application/ssml+xml",
                "X-Microsoft-OutputFormat": "audio-24khz-160kbitrate-mono-mp3",
                "Ocp-Apim-Subscription-Key": "azure-secret",
            },
            post.call_args.kwargs["headers"],
        )
        self.assertNotIn("Authorization", post.call_args.kwargs["headers"])
        self.assertNotIn("Bearer", str(post.call_args.kwargs["headers"]))
        self.assertNotIn("json", post.call_args.kwargs)
        ssml = post.call_args.kwargs["data"]
        self.assertIn('name="en-US-Ethan:MAI-Voice-2.1"', ssml)
        self.assertIn('A &amp; &lt;tag&gt; "quoted"', ssml)
        self.assertIn('<mstts:express-as style="excited" styledegree="1.2">', ssml)
        self.assertIn('<prosody rate="+25%">', ssml)
        self.assertNotIn("must never enter Azure SSML", ssml)

    def test_azure_speech_native_adapter_supports_flash_voice_and_custom_format(self):
        settings = {
            "service": tts_handler.OPENAI_COMPAT_SERVICE,
            "openai_audio_endpoint": "azure-speech-mai-voice-2",
            "xtts_model": "MAI-Voice-2-Flash",
            "speaker": "en-US-Ethan:MAI-Voice-2-Flash",
            "azure_speech_output_format": "riff-24khz-16bit-mono-pcm",
            "provider_configs": [
                {
                    "id": "azure-speech-mai-voice-2",
                    "provider": "azure",
                    "api_base": "https://westus.tts.speech.microsoft.com",
                    "adapter": "azure_speech",
                    "speech_path": "/cognitiveservices/v1",
                    "auth_mode": "subscription-key",
                    "api_key": "secret",
                    "models": ["MAI-Voice-2", "MAI-Voice-2-Flash"],
                    "voices": ["en-US-Ethan:MAI-Voice-2-Flash"],
                    "voice_catalogues": {
                        "MAI-Voice-2-Flash": ["en-US-Ethan:MAI-Voice-2-Flash"]
                    },
                    "default_model": "MAI-Voice-2-Flash",
                    "default_voice": "en-US-Ethan:MAI-Voice-2-Flash",
                }
            ],
        }
        with patch("pandrator.logic.tts_handler.requests.post") as post:
            post.return_value.status_code = 200
            tts_handler._request_openai_compatible_audio("Flash", settings)

        self.assertEqual(
            "riff-24khz-16bit-mono-pcm",
            post.call_args.kwargs["headers"]["X-Microsoft-OutputFormat"],
        )
        self.assertIn("en-US-Ethan:MAI-Voice-2.1-Flash", post.call_args.kwargs["data"])
        self.assertIn('<prosody rate="+0%">', post.call_args.kwargs["data"])
        self.assertNotIn("express-as", post.call_args.kwargs["data"])

    def test_azure_speech_rejects_invalid_style_degree(self):
        settings = {
            "speed": 1,
            "azure_speech_style": "excited",
            "azure_speech_style_degree": "loud-ish",
        }

        with self.assertRaisesRegex(ValueError, "style degree"):
            tts_handler._azure_speech_ssml(
                "Text", "MAI-Voice-2", "en-US-Ethan:MAI-Voice-2", settings
            )

    def test_azure_speech_native_adapter_rejects_invalid_configuration(self):
        base = {
            "service": tts_handler.OPENAI_COMPAT_SERVICE,
            "openai_audio_endpoint": "azure",
            "model": "MAI-Voice-2",
            "voice": "en-US-Ethan:MAI-Voice-2",
            "provider_configs": [
                {
                    "id": "azure",
                    "provider": "azure",
                    "api_base": "https://eastus.tts.speech.microsoft.com",
                    "adapter": "azure_speech",
                    "speech_path": "/cognitiveservices/v1",
                    "auth_mode": "subscription-key",
                    "api_key": "secret",
                    "models": ["MAI-Voice-2"],
                    "voices": ["en-US-Ethan:MAI-Voice-2"],
                    "voice_catalogues": {"MAI-Voice-2": ["en-US-Ethan:MAI-Voice-2"]},
                    "default_model": "MAI-Voice-2",
                    "default_voice": "en-US-Ethan:MAI-Voice-2",
                }
            ],
        }
        cases = (
            (
                {"api_base": "https://YOUR-REGION.tts.speech.microsoft.com"},
                "HTTPS base URL",
            ),
            ({"api_base": "http://eastus.tts.speech.microsoft.com"}, "HTTPS base URL"),
            ({"api_key": ""}, "subscription key"),
            ({"default_model": ""}, "model"),
            ({"default_voice": ""}, "voice"),
            ({"voice": "cloned-voice"}, "published prebuilt voice"),
        )
        for override, expected in cases:
            with self.subTest(expected=expected):
                settings = dict(base)
                settings["provider_configs"] = [
                    {**base["provider_configs"][0], **override}
                ]
                if "default_model" in override:
                    settings["model"] = ""
                if "default_voice" in override:
                    settings["voice"] = ""
                if "voice" in override:
                    settings["voice"] = override["voice"]
                with self.assertRaisesRegex(ValueError, expected):
                    tts_handler._request_openai_compatible_audio("text", settings)

    def test_vertex_tts_wraps_raw_pcm_as_wav(self):
        pcm = b"\x00\x00\x01\x00"
        response = Mock()
        response.ok = True
        response.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"inlineData": {"data": base64.b64encode(pcm).decode()}}
                        ]
                    }
                }
            ]
        }
        settings = {
            "service": tts_handler.VERTEX_SERVICE,
            "model": "gemini-2.5-flash-tts",
            "voice": "Kore",
            "generation_prompt": "Speak brightly, with a quick conversational rhythm.",
            "provider_configs": [{"id": "vertex_ai", "vertex_location": "us-central1"}],
        }
        with (
            patch(
                "pandrator.logic.tts_handler._vertex_access_token",
                return_value=("token", "project"),
            ),
            patch(
                "pandrator.logic.tts_handler.requests.post", return_value=response
            ) as post,
        ):
            audio_response = tts_handler._request_vertex_ai_audio("Hello", settings)

        self.assertTrue(audio_response.content.startswith(b"RIFF"))
        self.assertIn(
            "/projects/project/locations/us-central1/", post.call_args.args[0]
        )
        self.assertEqual(
            "Bearer token", post.call_args.kwargs["headers"]["Authorization"]
        )
        self.assertEqual(
            "AUDIO",
            post.call_args.kwargs["json"]["generationConfig"]["responseModalities"][0],
        )
        prompt = post.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"]
        self.assertIn("Speaking directions:", prompt)
        self.assertIn("Speak brightly", prompt)
        self.assertIn("Transcript:\nHello", prompt)

    def test_provider_model_ids_and_defaults_are_distinct(self):
        self.assertEqual(
            [
                "gemini-3.8-flash-tts",
                "gemini-3.8-flash-lite-tts",
                "gemini-3.1-flash-tts-preview",
                "gemini-2.5-flash-preview-tts",
                "gemini-2.5-pro-preview-tts",
            ],
            tts_handler.GEMINI_TTS_MODELS,
        )
        self.assertEqual(
            [
                "gemini-3.8-flash-tts",
                "gemini-3.8-flash-lite-tts",
                "gemini-3.1-flash-tts-preview",
                "gemini-2.5-flash-tts",
                "gemini-2.5-flash-lite-preview-tts",
                "gemini-2.5-pro-tts",
            ],
            tts_handler.VERTEX_TTS_MODELS,
        )
        self.assertEqual(
            "gemini-2.5-flash-preview-tts",
            tts_handler._normalize_model_for_provider(
                "gemini-2.5-flash-tts", tts_handler.GEMINI_PROVIDER
            ),
        )
        self.assertEqual(
            "gemini-2.5-flash-tts",
            tts_handler._normalize_model_for_provider(
                "gemini-2.5-flash-preview-tts", tts_handler.VERTEX_PROVIDER
            ),
        )
        self.assertEqual(
            "gemini-3.1-flash-tts-preview",
            tts_handler._normalize_model_for_provider(
                "gemini-3.1-flash-tts-preview", tts_handler.VERTEX_PROVIDER
            ),
        )

        self.assertEqual("gemini-3.8-flash-tts", tts_handler.GEMINI_AUDIO_DEFAULT_MODEL)
        self.assertEqual("gemini-3.8-flash-tts", tts_handler.VERTEX_AUDIO_DEFAULT_MODEL)

        services = {item["id"]: item for item in tts_handler.get_service_configs({})}
        self.assertEqual(tts_handler.GEMINI_TTS_MODELS, services["gemini"]["models"])
        self.assertEqual(tts_handler.VERTEX_TTS_MODELS, services["vertex_ai"]["models"])
        self.assertEqual("gemini-3.8-flash-tts", services["gemini"]["default_model"])
        self.assertEqual("gemini-3.8-flash-tts", services["vertex_ai"]["default_model"])
        self.assertEqual(
            tts_handler.GEMINI_TTS_MODELS,
            services["gemini"][tts_handler.GENERATION_PROMPT_MODELS_FIELD],
        )
        self.assertEqual(
            tts_handler.VERTEX_TTS_MODELS,
            services["vertex_ai"][tts_handler.GENERATION_PROMPT_MODELS_FIELD],
        )

    def test_generation_prompt_capabilities_are_model_specific(self):
        services = {item["id"]: item for item in tts_handler.get_service_configs({})}
        self.assertEqual(
            [model for model in tts_handler.OPENAI_TTS_MODELS if model.startswith("gpt-4o-mini-tts")],
            services["openai"][tts_handler.GENERATION_PROMPT_MODELS_FIELD],
        )
        self.assertEqual(
            tts_handler.GEMINI_TTS_MODELS,
            services["gemini"][tts_handler.GENERATION_PROMPT_MODELS_FIELD],
        )
        self.assertEqual(
            tts_handler.VERTEX_TTS_MODELS,
            services["vertex_ai"][tts_handler.GENERATION_PROMPT_MODELS_FIELD],
        )
        qwen_directions = services["kobold_qwen"][tts_handler.GENERATION_PROMPT_MODELS_FIELD]
        assert isinstance(qwen_directions, list)
        self.assertIn(
            "Prebuilt Voices",
            qwen_directions,
        )
        self.assertNotIn(
            "Voice Cloning",
            qwen_directions,
        )
        audio_directions = services["audio_cpp"][tts_handler.GENERATION_PROMPT_MODELS_FIELD]
        assert isinstance(audio_directions, list)
        self.assertTrue(
            {
                "qwen3_tts_1_7b_customvoice_q8_0",
                "qwen3_tts_1_7b_voicedesign_q8_0",
                "fish_audio_s2_pro_q8_0",
                "breeze_tts_2_q8_0",
                "voxcpm2_q8_0",
                "omnivoice_q8_0",
                "fireredtts3_instruct_q8_0",
                "cosyvoice3_q8_0",
            }.issubset(audio_directions)
        )
        self.assertNotIn("qwen3_tts_1_7b_base_q8_0", audio_directions)
        self.assertNotIn("qwen3_tts_0_6b_customvoice_q8_0", audio_directions)

    def test_openai_generation_prompt_uses_instructions_only_on_capable_model(self):
        endpoint = {
            "name": "OpenAI",
            "provider": "openai",
            "default_voice": "alloy",
        }
        settings = {
            "xtts_model": "gpt-4o-mini-tts",
            "speaker": "alloy",
            "generation_prompt": "Speak like a patient documentary narrator.",
        }
        payload = tts_handler._build_openai_compatible_audio_payload(
            "A short transcript.", settings, endpoint
        )
        self.assertEqual(
            "Speak like a patient documentary narrator.", payload["instructions"]
        )
        self.assertEqual("A short transcript.", payload["input"])

        settings["xtts_model"] = "tts-1-hd"
        classic_payload = tts_handler._build_openai_compatible_audio_payload(
            "A short transcript.", settings, endpoint
        )
        self.assertNotIn("instructions", classic_payload)

    def test_gemini_generation_prompt_is_combined_with_labeled_transcript(self):
        payload = tts_handler._build_openai_compatible_audio_payload(
            "The transcript must remain unchanged.",
            {
                "xtts_model": "gemini-2.5-flash-tts",
                "speaker": "Kore",
                "generation_prompt": "Warm and reassuring, with deliberate pauses.",
            },
            {"name": "Google Gemini", "provider": "gemini"},
        )
        self.assertNotIn("instructions", payload)
        self.assertIn("Speaking directions:\nWarm and reassuring", payload["input"])
        self.assertIn(
            "Transcript:\nThe transcript must remain unchanged.", payload["input"]
        )
        self.assertNotEqual("The transcript must remain unchanged.", payload["input"])

    def test_gemini_api_uses_gemini_model_ids_for_litellm_and_direct_requests(self):
        cases = (
            ("gemini-2.5-flash-tts", "gemini-2.5-flash-preview-tts"),
            ("gemini-2.5-flash-preview-tts", "gemini-2.5-flash-preview-tts"),
        )
        for selected_model, expected_model in cases:
            with self.subTest(selected_model=selected_model):
                payload = tts_handler._build_openai_compatible_audio_payload(
                    "Hello",
                    {"xtts_model": selected_model, "speaker": "Kore"},
                    {
                        "name": tts_handler.GEMINI_SERVICE,
                        "provider": tts_handler.GEMINI_PROVIDER,
                    },
                )
                speech = Mock()
                raw_response = Mock()
                raw_response.status_code = 200
                raw_response.headers = {}
                raw_response.url = "https://example.test"
                litellm_response = Mock()
                litellm_response.content = b"audio"
                litellm_response.response = raw_response
                speech.return_value = litellm_response
                with patch(
                    "pandrator.logic.tts_handler._get_litellm_speech_client",
                    return_value=speech,
                ):
                    tts_handler._request_litellm_audio(
                        payload,
                        {
                            "name": tts_handler.GEMINI_SERVICE,
                            "provider": tts_handler.GEMINI_PROVIDER,
                            "base_url": tts_handler.GEMINI_AUDIO_BASE_URL,
                            "api_key": "test-key",
                        },
                    )
                self.assertEqual(
                    f"gemini/{expected_model}",
                    speech.call_args.kwargs["model"],
                )

                settings = {
                    "service": tts_handler.GEMINI_SERVICE,
                    "xtts_model": selected_model,
                    "speaker": "Kore",
                    "provider_configs": [{"id": "gemini", "direct_http": True}],
                }
                response = Mock(ok=True)
                response.json.return_value = {
                    "candidates": [{"content": {"parts": [{"inlineData": {
                        "mimeType": "audio/L16;rate=24000",
                        "data": base64.b64encode(b"\x00\x00\x01\x00").decode(),
                    }}]}}]
                }
                with patch(
                    "pandrator.logic.tts_handler.requests.post",
                    return_value=response,
                ) as post:
                    audio = tts_handler._request_openai_compatible_audio("Hello", settings)
                self.assertTrue(audio.content.startswith(b"RIFF"))
                self.assertIn(
                    f"/models/{expected_model}:generateContent", post.call_args.args[0]
                )
                self.assertEqual(selected_model, settings["xtts_model"])

    def test_gemini_direct_and_litellm_fallback_use_native_audio_contract(self):
        pcm = b"\x00\x00\x01\x00"
        for direct_http in (True, False):
            with self.subTest(direct_http=direct_http):
                settings = {
                    "service": tts_handler.GEMINI_SERVICE,
                    "xtts_model": "gemini-3.1-flash-tts-preview",
                    "speaker": "Kore",
                    "generation_prompt": "Speak calmly.",
                    "provider_configs": [{"id": "gemini", "api_key": "test-key",
                                          "direct_http": direct_http}],
                }
                response = Mock(ok=True)
                response.json.return_value = {
                    "candidates": [{"content": {"parts": [
                        {"text": "metadata"},
                        {"inline_data": {"mime_type": "audio/L16; rate=16000; channels=1",
                                         "data": base64.b64encode(pcm).decode()}},
                    ]}}]
                }
                with (
                    patch.dict("os.environ", {"GEMINI_API_KEY": ""}),
                    patch("pandrator.logic.tts_handler._request_litellm_audio",
                          side_effect=RuntimeError("LiteLLM failed")) as litellm,
                    patch("pandrator.logic.tts_handler.requests.post",
                          return_value=response) as post,
                ):
                    audio = tts_handler._request_openai_compatible_audio("Hello.", settings)
                if direct_http:
                    litellm.assert_not_called()
                else:
                    litellm.assert_called_once()
                self.assertEqual(
                    "https://generativelanguage.googleapis.com/v1beta/models/"
                    "gemini-3.1-flash-tts-preview:generateContent",
                    post.call_args.args[0],
                )
                self.assertEqual("test-key", post.call_args.kwargs["headers"]["x-goog-api-key"])
                self.assertNotIn("Authorization", post.call_args.kwargs["headers"])
                self.assertEqual(tts_handler.TTS_GENERATION_TIMEOUT_SECONDS,
                                 post.call_args.kwargs["timeout"])
                body = post.call_args.kwargs["json"]
                self.assertEqual(["AUDIO"], body["generationConfig"]["responseModalities"])
                self.assertEqual("Kore", body["generationConfig"]["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"])
                prompt = body["contents"][0]["parts"][0]["text"]
                self.assertIn("Speaking directions:\nSpeak calmly.", prompt)
                self.assertIn("Transcript:\nHello.", prompt)
                with wave.open(io.BytesIO(audio.content), "rb") as wav_file:
                    self.assertEqual(16000, wav_file.getframerate())
                    self.assertEqual(pcm, wav_file.readframes(2))

    def test_gemini_litellm_success_does_not_use_direct_http(self):
        settings = {"service": tts_handler.GEMINI_SERVICE,
                    "xtts_model": "gemini-3.1-flash-tts-preview"}
        audio = Mock()
        with (
            patch("pandrator.logic.tts_handler._request_litellm_audio",
                  return_value=audio) as litellm,
            patch("pandrator.logic.tts_handler.requests.post") as post,
        ):
            self.assertIs(audio, tts_handler._request_openai_compatible_audio("Hello.", settings))
        litellm.assert_called_once()
        post.assert_not_called()

    def test_gemini_native_preserves_non_success_and_rejects_invalid_audio(self):
        settings = {
            "service": tts_handler.GEMINI_SERVICE,
            "xtts_model": "gemini-3.1-flash-tts-preview",
            "provider_configs": [{"id": "gemini", "direct_http": True}],
        }
        failure = Mock(ok=False, status_code=429)
        with patch("pandrator.logic.tts_handler.requests.post", return_value=failure):
            self.assertIs(
                failure, tts_handler._request_openai_compatible_audio("Hello.", settings)
            )
        for parts in ([{"text": "no audio"}],
                      [{"inlineData": {"mimeType": "audio/L16;rate=24000", "data": "?"}}],
                      [{"inlineData": {"mimeType": "audio/mp3", "data": "AAAA"}}]):
            with self.subTest(parts=parts):
                response = Mock(ok=True)
                response.json.return_value = {"candidates": [{"content": {"parts": parts}}]}
                with patch("pandrator.logic.tts_handler.requests.post", return_value=response):
                    with self.assertRaisesRegex(RuntimeError, "no decodable audio"):
                        tts_handler._request_openai_compatible_audio("Hello.", settings)

    def test_custom_gemini_proxy_keeps_its_direct_http_contract(self):
        settings = {
            "service": tts_handler.OPENAI_COMPAT_SERVICE,
            "openai_audio_endpoint": "gemini-proxy",
            "xtts_model": "gemini-3.1-flash-tts-preview",
            "provider_configs": [{
                "id": "gemini-proxy", "provider": "gemini",
                "api_base": "https://proxy.example.test",
                "speech_path": "/openai/audio/speech", "direct_http": True,
                "api_key": "proxy-key",
            }],
        }
        response = Mock(status_code=200)
        with patch("pandrator.logic.tts_handler.requests.post", return_value=response) as post:
            self.assertIs(response, tts_handler._request_openai_compatible_audio("Hi.", settings))
        self.assertEqual("https://proxy.example.test/openai/audio/speech", post.call_args.args[0])
        self.assertEqual("gemini-3.1-flash-tts-preview", post.call_args.kwargs["json"]["model"])
        self.assertNotIn("generationConfig", post.call_args.kwargs["json"])

    def test_vertex_default_location_is_global(self):
        self.assertEqual("global", tts_handler.VERTEX_AUDIO_DEFAULT_LOCATION)
        service = tts_handler.get_service_config({}, tts_handler.VERTEX_PROVIDER)
        assert service is not None
        self.assertEqual("global", service["vertex_location"])
        output = io.BytesIO()
        with wave.open(output, "wb") as wav_file:
            wav_file.setnchannels(1)
            wav_file.setsampwidth(2)
            wav_file.setframerate(24000)
            wav_file.writeframes(b"\x00\x00\x01\x00")
        response = Mock(ok=True)
        response.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "inlineData": {
                                    "data": base64.b64encode(output.getvalue()).decode()
                                }
                            }
                        ]
                    }
                }
            ]
        }
        with (
            patch(
                "pandrator.logic.tts_handler._vertex_access_token", return_value=("token", "project")
            ),
            patch("pandrator.logic.tts_handler.requests.post", return_value=response) as post,
        ):
            tts_handler._request_vertex_ai_audio("Hello.", {"service": tts_handler.VERTEX_SERVICE})
        self.assertIn("/locations/global/", post.call_args.args[0])

    def test_vertex_request_maps_gemini_api_ids_to_vertex_model_ids(self):
        cases = (
            ("gemini-2.5-flash-preview-tts", "gemini-2.5-flash-tts"),
            ("gemini-2.5-flash-tts", "gemini-2.5-flash-tts"),
        )
        pcm = b"\x00\x00\x01\x00"
        for selected_model, expected_model in cases:
            with self.subTest(selected_model=selected_model):
                response = Mock()
                response.ok = True
                response.json.return_value = {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {"inlineData": {"data": base64.b64encode(pcm).decode()}}
                                ]
                            }
                        }
                    ]
                }
                settings = {
                    "service": tts_handler.VERTEX_SERVICE,
                    "model": selected_model,
                    "voice": "Kore",
                    "provider_configs": [
                        {"id": "vertex_ai", "vertex_location": "us-central1"}
                    ],
                }
                with (
                    patch(
                        "pandrator.logic.tts_handler._vertex_access_token",
                        return_value=("token", "project"),
                    ),
                    patch(
                        "pandrator.logic.tts_handler.requests.post",
                        return_value=response,
                    ) as post,
                ):
                    tts_handler._request_vertex_ai_audio("Hello", settings)
                self.assertIn(
                    f"/models/{expected_model}:generateContent",
                    post.call_args.args[0],
                )
                self.assertEqual(selected_model, settings["model"])

    def test_json_speech_response_reports_provider_error_instead_of_audio_decode_noise(
        self,
    ):
        response = Mock()
        response.headers = {"Content-Type": "application/json"}
        response.content = b'{"detail":"voice is unavailable"}'
        response.json.return_value = {"detail": "voice is unavailable"}
        with self.assertRaisesRegex(RuntimeError, "voice is unavailable"):
            tts_handler._decode_audio_response(response)

    def test_first_class_services_are_separate_from_custom_providers(self):
        settings = {
            "provider_configs": [
                {
                    "id": "openai",
                    "name": "OpenAI",
                    "api_base": "https://openai.example/v1",
                },
                {
                    "id": "magpie",
                    "name": "Magpie",
                    "api_base": "http://127.0.0.1:9999",
                },
                {
                    "id": "my-server",
                    "name": "My Server",
                    "provider": "openai",
                    "api_base": "http://127.0.0.1:9000/v1",
                },
            ],
            "service_configs": [],
        }

        custom_providers = tts_handler.get_provider_configs(settings)
        self.assertEqual(
            [provider["id"] for provider in custom_providers], ["my-server"]
        )

        services = {
            service["id"]: service
            for service in tts_handler.get_service_configs(settings)
        }
        self.assertEqual(services["openai"]["api_base"], "https://openai.example/v1")
        self.assertEqual(services["magpie"]["api_base"], "http://127.0.0.1:9999")

    def test_service_config_cache_copies_only_selected_record_and_isolates_mutations(self):
        settings = {"service_configs": [{"id": "openai", "api_base": "https://one.example"}]}
        cache = {}
        with patch.object(
            tts_service_catalogue,
            "_default_service_config_templates",
            wraps=tts_service_catalogue._default_service_config_templates,
        ) as build:
            selected = tts_handler.get_service_config(settings, "OpenAI", cache)
            assert selected is not None
            selected["api_base"] = "https://changed.example"
            selected_models = selected["models"]
            assert isinstance(selected_models, list)
            selected_models.append("changed-model")
            first_fresh = tts_handler.get_service_config(settings, "openai", cache)
            assert first_fresh is not None
            self.assertEqual(first_fresh["api_base"], "https://one.example")
            first_fresh_models = first_fresh["models"]
            assert isinstance(first_fresh_models, list)
            self.assertNotIn("changed-model", first_fresh_models)
            catalogue = tts_handler.get_service_configs(settings, cache)
            catalogue_models = catalogue[0]["models"]
            assert isinstance(catalogue_models, list)
            catalogue_models.append("another-model")
            second_fresh = tts_handler.get_service_config(settings, "openai", cache)
            assert second_fresh is not None
            second_fresh_models = second_fresh["models"]
            assert isinstance(second_fresh_models, list)
            self.assertNotIn("another-model", second_fresh_models)
            self.assertEqual(build.call_count, 1)
            changed_settings = {
                "service_configs": [{"id": "openai", "api_base": "https://two.example"}]
            }
            changed = tts_handler.get_service_config(changed_settings, "openai", cache)
            assert changed is not None
            self.assertEqual(changed["api_base"], "https://two.example")
            self.assertEqual(build.call_count, 2)

    def test_first_class_cloud_service_and_custom_endpoint_resolve_separately(self):
        settings = {
            "service": tts_handler.GEMINI_SERVICE,
            "service_configs": [
                {
                    "id": "gemini",
                    "name": "Google Gemini",
                    "kind": "commercial",
                    "provider": "gemini",
                    "api_base": "https://gemini.example/openai",
                },
            ],
            "provider_configs": [],
            "openai_audio_endpoint": "",
        }

        endpoint, error = tts_handler.resolve_openai_audio_endpoint(settings)
        self.assertEqual(error, "")
        assert endpoint is not None
        self.assertEqual(endpoint["name"], "gemini")
        self.assertEqual(endpoint["base_url"], "https://gemini.example/openai")

        settings["service"] = tts_handler.OPENAI_COMPAT_SERVICE
        settings["openai_audio_endpoint"] = "gemini"
        endpoint, error = tts_handler.resolve_openai_audio_endpoint(settings)
        self.assertIsNone(endpoint)
        self.assertIn("No custom", error)

    def test_custom_provider_cannot_use_first_class_service_name(self):
        success, providers, provider_id, message = tts_handler.save_provider(
            {},
            provider_name="Magpie",
            provider_type="openai",
            api_base="http://127.0.0.1:9999",
        )

        self.assertFalse(success)
        self.assertEqual(providers, [])
        self.assertEqual(provider_id, "")
        self.assertIn("first-class", message)

    def test_generic_provider_adapter_round_trip_has_no_openai_catalog_defaults(self):
        success, providers, provider_id, message = tts_handler.save_provider(
            {"provider_configs": []},
            provider_name="StyleTTS Local",
            provider_type="openai",
            api_base="http://127.0.0.1:8000",
            adapter_config={
                "adapter": "generic_json",
                "speech_path": "/generate",
                "request_fields": {
                    "text": "text",
                    "model": "",
                    "voice": "speaker",
                    "speed": "",
                    "format": "",
                },
            },
        )

        self.assertTrue(success, message)
        self.assertEqual(provider_id, "styletts-local")
        self.assertEqual(providers[0]["adapter"], "generic_json")
        self.assertEqual(providers[0]["speech_path"], "/generate")
        self.assertEqual(providers[0]["models"], [])
        self.assertEqual(providers[0]["voices"], [])

    def test_generic_provider_generation_uses_discovered_mapping(self):
        settings = {
            "service": tts_handler.OPENAI_COMPAT_SERVICE,
            "openai_audio_endpoint": "styletts-local",
            "xtts_model": "",
            "speaker": "alice",
            "speed": 1.2,
            "provider_configs": [
                {
                    "id": "styletts-local",
                    "name": "StyleTTS Local",
                    "provider": "openai",
                    "api_base": "http://127.0.0.1:8000",
                    "adapter": "generic_json",
                    "speech_path": "/generate",
                    "request_fields": {
                        "text": "text",
                        "model": "",
                        "voice": "speaker",
                        "speed": "rate",
                        "format": "",
                    },
                    "request_defaults": {"language": "en"},
                }
            ],
        }

        with patch("pandrator.logic.tts_handler.requests.post") as mock_post:
            tts_handler._request_openai_compatible_audio("Hello", settings)

        mock_post.assert_called_once()
        _, kwargs = mock_post.call_args
        self.assertEqual(mock_post.call_args.args[0], "http://127.0.0.1:8000/generate")
        self.assertEqual(kwargs["headers"], {})
        self.assertEqual(
            kwargs["json"],
            {"language": "en", "text": "Hello", "speaker": "alice", "rate": 1.2},
        )

    def test_audio_cpp_provider_round_trip_preserves_adapter(self):
        profile = tts_provider_profiles.get_tts_provider_profile("audio-cpp-experimental")
        assert profile is not None
        success, providers, provider_id, message = tts_handler.save_provider(
            {"provider_configs": []},
            provider_name=profile["name"],
            provider_type=profile["provider"],
            api_base=profile["api_base"],
            models=profile["models"],
            voices=profile["voices"],
            supports_prebuilt_voices=profile["supports_prebuilt_voices"],
            provider_id=profile["id"],
            adapter_config=profile,
        )

        self.assertTrue(success, message)
        self.assertEqual("audio-cpp-experimental", provider_id)
        self.assertEqual("audio_cpp", providers[0]["adapter"])
        models = providers[0]["models"]
        assert isinstance(models, list)
        self.assertIn("qwen3_tts_1_7b_base_q8_0", models)
        self.assertIn("fireredtts3_base_q8_0", models)

    def test_audio_cpp_generation_sends_language_and_omits_empty_voice(self):
        settings = {
            "service": tts_handler.OPENAI_COMPAT_SERVICE,
            "openai_audio_endpoint": "audio-cpp-experimental",
            "xtts_model": "chatterbox",
            "speaker": "",
            "language": "pl",
            "generation_prompt": "Warm and measured delivery.",
            "speed": 1.5,
            "audio_cpp_reference_text": "Reference transcript.",
            "provider_configs": [
                {
                    "id": "audio-cpp-experimental",
                    "name": "audio.cpp",
                    "provider": "openai",
                    "api_base": "http://127.0.0.1:8080",
                    "adapter": "audio_cpp",
                    "speech_path": "/v1/audio/speech",
                    "models": [],
                    "voices": [],
                    "auth_mode": "none",
                }
            ],
        }

        with patch("pandrator.logic.tts_handler.requests.post") as post:
            tts_handler._request_openai_compatible_audio("Cześć", settings)

        self.assertEqual(
            "http://127.0.0.1:8080/v1/audio/speech", post.call_args.args[0]
        )
        self.assertEqual(
            {
                "model": "chatterbox",
                "input": "Cześć",
                "response_format": "wav",
                "speed": 1.5,
                "language": "pl",
                # Chatterbox's native transport policy supplies its chunk size.
                "options": {"text_chunk_size": 128},
                # Its spec lists no reference_text: it clones from the recording.
            },
            post.call_args.kwargs["json"],
        )
        self.assertEqual({}, post.call_args.kwargs["headers"])

    def test_audio_cpp_serializes_full_width_seed_as_string(self):
        endpoint = {"default_model": "magpie-tts", "default_voice": ""}
        safe = tts_handler._build_audio_cpp_audio_payload(
            "Hello",
            {"audio_cpp_seed": 2**53 - 1},
            endpoint,
        )
        full_width = tts_handler._build_audio_cpp_audio_payload(
            "Hello",
            {"audio_cpp_seed": 2**53},
            endpoint,
        )

        self.assertEqual(2**53 - 1, safe["seed"])
        self.assertEqual(str(2**53), full_width["seed"])

    def test_audio_cpp_qwen_uses_reviewed_transcript_or_xvector_fallback(self):
        endpoint = {
            "default_model": "qwen3_tts_1_7b_base_q8_0",
            "model_catalog": tts_provider_profiles.AUDIO_CPP_MODEL_CATALOG,
        }
        voice_ref = {"type": "base64", "data": "data:audio/wav;base64,UklGRg=="}

        reviewed = tts_handler._build_audio_cpp_audio_payload(
            "Hello",
            {
                "audio_cpp_voice_ref": voice_ref,
                "audio_cpp_reference_text": "Reviewed words.",
                "language": "en-US",
            },
            endpoint,
        )
        unreviewed = tts_handler._build_audio_cpp_audio_payload(
            "Hello",
            {"audio_cpp_voice_ref": voice_ref, "language": "en"},
            endpoint,
        )

        self.assertEqual("English", reviewed["language"])
        self.assertEqual("Reviewed words.", reviewed["reference_text"])
        self.assertFalse(reviewed["options"]["x_vector_only_mode"])
        self.assertTrue(unreviewed["options"]["x_vector_only_mode"])

    def test_audio_cpp_inline_reference_replaces_cached_voice_for_cloning_models(self):
        reference = {"type": "base64", "data": "data:audio/wav;base64,UklGRg=="}
        for model in tts_provider_profiles.AUDIO_CPP_MODEL_CATALOG:
            if model.get("voice_mode") in {"prebuilt", "design", "unknown", "none"}:
                continue
            with self.subTest(model=model["id"]):
                settings = {
                    "model": model["id"],
                    "speaker": "pandrator-linked-speaker",
                    "audio_cpp_voice_ref": reference,
                    "audio_cpp_reference_text": "Reviewed words.",
                }
                if model.get("family") == "auk":
                    settings["generation_prompt"] = "A warm, clear adult voice."
                payload = tts_handler._build_audio_cpp_audio_payload("Hello", settings, {})
                self.assertEqual(reference, payload["voice_ref"])
                self.assertNotIn("voice", payload)
                self.assertEqual("pandrator-linked-speaker", settings["speaker"])

    def test_audio_cpp_preserves_server_voice_presets_without_inline_reference(self):
        for model, voice in (("pocket_tts", "alba"), ("voxcpm2_q8_0", "server-preset")):
            with self.subTest(model=model):
                payload = tts_handler._build_audio_cpp_audio_payload(
                    "Hello", {"model": model, "voice": voice}, {}
                )
                self.assertEqual(voice, payload["voice"])
                self.assertNotIn("voice_ref", payload)

    def test_audio_cpp_omnivoice_rejects_unreviewed_linked_reference(self):
        with self.assertRaisesRegex(ValueError, "reviewed transcript"):
            tts_handler._build_audio_cpp_audio_payload(
                "Hello",
                {
                    "xtts_model": "omnivoice_q8_0",
                    "audio_cpp_voice_ref": {
                        "type": "base64",
                        "data": "data:audio/wav;base64,UklGRg==",
                    },
                },
                {},
            )

    def test_audio_cpp_breeze_supports_design_and_optional_voice_cloning(self):
        endpoint = {
            "default_model": "breeze_tts_2_q8_0",
            "model_catalog": tts_provider_profiles.AUDIO_CPP_MODEL_CATALOG,
        }
        designed = tts_handler._build_audio_cpp_audio_payload(
            "Hello",
            {
                "language": "en-US",
                "generation_prompt": "A calm, low documentary voice.",
            },
            endpoint,
        )
        cloned = tts_handler._build_audio_cpp_audio_payload(
            "Hello",
            {
                "audio_cpp_voice_ref": {"type": "base64", "data": "data:audio/wav;base64,UklGRg=="},
                "audio_cpp_reference_text": "Reviewed reference words.",
            },
            endpoint,
        )

        self.assertEqual("A calm, low documentary voice.", designed["instructions"])
        self.assertNotIn("language", designed)
        self.assertNotIn("voice_ref", designed)
        self.assertEqual("Reviewed reference words.", cloned["reference_text"])
        self.assertEqual("base64", cloned["voice_ref"]["type"])
        self.assertEqual(
            "optional_cloning",
            tts_handler._audio_cpp_model_metadata("breeze_tts_2_q8_0", endpoint)[
                "voice_mode"
            ],
        )

    def test_audio_cpp_qwen_voicedesign_validates_prompt_language_seed_and_references(
        self,
    ):
        endpoint = {
            "default_model": "qwen3_tts_1_7b_voicedesign_q8_0",
            "model_catalog": tts_provider_profiles.AUDIO_CPP_MODEL_CATALOG,
        }
        designed = tts_handler._build_audio_cpp_audio_payload(
            "Bonjour",
            {
                "generation_prompt": "Warm, intimate delivery.",
                "language": "fr-FR",
                "speaker": "stale-voice",
                "audio_cpp_voice_ref": {"type": "base64", "data": "stale"},
                "audio_cpp_reference_text": "stale transcript",
                "audio_cpp_options": {
                    "x_vector_only_mode": True,
                    "reference_text": "stale transcript",
                    "temperature": 0.8,
                },
                "audio_cpp_seed": 2**32 - 1,
            },
            endpoint,
        )

        self.assertEqual("French", designed["language"])
        self.assertEqual("Warm, intimate delivery.", designed["instructions"])
        self.assertEqual(2**32 - 1, designed["seed"])
        for field in ("voice", "voice_ref", "reference_text"):
            self.assertNotIn(field, designed)
        self.assertEqual(
            {"temperature": 0.8, "text_chunk_size": 8192}, designed["options"]
        )

        with self.assertRaisesRegex(ValueError, "require instructions"):
            tts_handler._build_audio_cpp_audio_payload(
                "Bonjour",
                {"language": "fr"},
                endpoint,
            )
        with self.assertRaisesRegex(ValueError, "does not support language"):
            tts_handler._build_audio_cpp_audio_payload(
                "Bonjour",
                {"generation_prompt": "Warm", "language": "pl"},
                endpoint,
            )
        for seed in (-1, 2**32):
            with self.subTest(seed=seed), self.assertRaisesRegex(
                ValueError, "between 0 and 4294967295"
            ):
                tts_handler._build_audio_cpp_audio_payload(
                    "Bonjour",
                    {"generation_prompt": "Warm", "audio_cpp_seed": seed},
                    endpoint,
                )

    def test_audio_cpp_qwen_voicedesign_accepts_all_published_languages(self):
        endpoint = {
            "default_model": "qwen3_tts_1_7b_voicedesign_q8_0",
            "model_catalog": tts_provider_profiles.AUDIO_CPP_MODEL_CATALOG,
        }
        languages = ("zh", "en", "ja", "ko", "de", "fr", "ru", "pt", "es", "it")
        for language in languages:
            with self.subTest(language=language):
                payload = tts_handler._build_audio_cpp_audio_payload(
                    "Voice design text",
                    {"generation_prompt": "Warm", "language": language},
                    endpoint,
                )
                self.assertIn("language", payload)

    def test_audio_cpp_language_contract_for_every_catalogue_model(self):
        expected_by_family = {
            "qwen3_tts": "English", "fireredtts3": "English",
            "magpie_tts": "en", "chatterbox": "en", "omnivoice": "en",
            "fish_audio_s2": None, "voxcpm2": None, "pocket_tts": None,
            "breeze_tts": None,
        }
        for model in tts_provider_profiles.AUDIO_CPP_MODEL_CATALOG:
            if model["family"] not in expected_by_family or model["id"].startswith("pocket_tts_") and model["id"] != "pocket_tts_english_q8_0":
                continue
            with self.subTest(model=model["id"]):
                language = "ar" if model["id"].startswith("voicetut_tts_") else "en-US"
                expected = "arz" if model["id"].startswith("voicetut_tts_") else expected_by_family[model["family"]]
                payload = tts_handler._build_audio_cpp_audio_payload(
                    "Test.", {"model": model["id"], "language": language,
                              "generation_prompt": "Warm delivery."}, {}
                )
                self.assertEqual(expected, payload.get("language"))

    def test_audio_cpp_firered_maps_languages_and_preserves_native_tags(self):
        cases = {
            "de": "German", "de-DE": "German", "German": "German",
            "pl": "Polish", "yue": "Cantonese", "zh": "Chinese",
            "ar": "Arabic", "uk": "Ukrainian", "ro": "Romanian",
            "el": "Greek", "cs": "Czech", "fi": "Finnish", "hi": "Hindi",
            "tr": "Turkish", "id": "Indonesian", "nl": "Dutch",
            "vi": "Vietnamese", "th": "Thai", "pt-BR": "Portuguese",
            "ZH_Minnan": "ZH_Minnan", "zh-shanghai": "ZH_Shanghai",
        }
        for language, expected in cases.items():
            with self.subTest(language=language):
                self.assertEqual(expected, tts_handler._audio_cpp_language(
                    "fireredtts3_base_q8_0", language
                ))
        with self.assertRaisesRegex(ValueError, "does not support language"):
            tts_handler._audio_cpp_language("fireredtts3_base_q8_0", "xx")

    def test_audio_cpp_language_mapping_uses_live_family_for_custom_model_id(self):
        payload = tts_handler._build_audio_cpp_audio_payload(
            "Test.", {"model": "my-cloner", "language": "de"},
            {"model_catalog": [{"id": "my-cloner", "family": "fireredtts3", "task": "clon"}]},
        )
        self.assertEqual("German", payload["language"])

    def test_audio_cpp_magpie_keeps_regional_arabic_and_portuguese(self):
        for language, expected in (("ar-AE", "ar-AE"), ("ar_SA", "ar-SA"),
                                   ("ar-MSA", "ar-MSA"), ("pt_BR", "pt-BR"),
                                   ("de-DE", "de")):
            with self.subTest(language=language):
                self.assertEqual(expected, tts_handler._audio_cpp_language("magpie_tts_q8_0", language))

    def test_audio_cpp_qwen_accepts_native_names_in_all_modes(self):
        for mode in ("base", "customvoice", "voicedesign"):
            payload = tts_handler._build_audio_cpp_audio_payload(
                "Test.", {"model": f"qwen3_tts_1_7b_{mode}_q8_0", "language": "German",
                          "generation_prompt": "Warm delivery."}, {}
            )
            self.assertEqual("German", payload["language"])

    def test_audio_cpp_english_pocket_package_rejects_language_switch(self):
        with self.assertRaisesRegex(ValueError, "English-only"):
            tts_handler._audio_cpp_language("pocket_tts_english_q8_0", "de")

    def test_audio_cpp_auto_language_is_omitted_for_every_family(self):
        for model in tts_provider_profiles.AUDIO_CPP_MODEL_CATALOG:
            with self.subTest(model=model["id"]):
                self.assertEqual("", tts_handler._audio_cpp_language(model["id"], "auto"))

    def test_audio_cpp_catalog_filters_non_speech_models_and_server_paths(self):
        model_response = Mock()
        model_response.json.return_value = {
            "data": [
                {
                    "id": "fish-audio-s2-pro",
                    "family": "fish_audio",
                    "task": "tts",
                    "mode": "offline",
                    "loaded": True,
                    "path": "/private/models/fish",
                },
                {"id": "qwen3-asr", "task": "asr", "path": "/private/asr"},
                {"id": "auk_qwen_q8_0", "task": "tts"},
                {"id": "vocos_mel_24khz", "task": "tts"},
                {"id": "personaplex_7b_v1_q8_0", "task": "tts"},
                {"id": "irodori_tts_v4_1_anime_q8_0", "task": "tts"},
                {
                    "id": "breeze-clone",
                    "family": "breeze_tts",
                    "task": "clon",
                    "mode": "offline",
                },
                {"id": "firered-clone", "task": "clon", "mode": "offline"},
            ]
        }
        voice_response = Mock()
        voice_response.json.return_value = {"voices": ["narrator", "narrator"]}
        with patch(
            "pandrator.logic.tts_handler.requests.get",
            side_effect=[model_response, voice_response],
        ) as get:
            models = tts_handler.get_audio_cpp_model_catalog("http://127.0.0.1:8080")
            voices = tts_handler.get_audio_cpp_voice_catalog(
                "http://127.0.0.1:8080", "fish-audio-s2-pro"
            )

        self.assertEqual(
            ["fish-audio-s2-pro", "breeze-clone", "firered-clone"],
            [item["id"] for item in models],
        )
        self.assertNotIn("path", models[0])
        self.assertEqual(["narrator"], voices)
        self.assertEqual(
            {"model": "fish-audio-s2-pro"}, get.call_args_list[1].kwargs["params"]
        )

    def test_openai_provider_generation_prioritizes_profile_speech_path(self):
        settings = {
            "service": tts_handler.OPENAI_COMPAT_SERVICE,
            "openai_audio_endpoint": "profile-server",
            "xtts_model": "tts-local",
            "speaker": "voice-local",
            "provider_configs": [
                {
                    "id": "profile-server",
                    "name": "Profile Server",
                    "provider": "openai",
                    "api_base": "http://127.0.0.1:9000",
                    "adapter": "openai_compatible",
                    "speech_path": "/custom/speech",
                    "models": ["tts-local"],
                    "voices": ["voice-local"],
                }
            ],
        }

        with (
            patch(
                "pandrator.logic.tts_handler._request_litellm_audio",
                side_effect=RuntimeError("use direct HTTP"),
            ),
            patch("pandrator.logic.tts_handler.requests.post") as mock_post,
        ):
            mock_post.return_value.status_code = 200
            tts_handler._request_openai_compatible_audio("Hello", settings)

        self.assertEqual(
            mock_post.call_args.args[0], "http://127.0.0.1:9000/custom/speech"
        )

    def test_service_base_url_uses_saved_default_and_active_session_override(self):
        settings = {
            "service": "Kokoro",
            "use_external_server": False,
            "external_server_url": "http://session.example:9999",
            "service_configs": [
                {
                    "id": "kokoro",
                    "name": "Kokoro",
                    "kind": "local",
                    "api_base": "http://saved.example:8880",
                },
            ],
            "provider_configs": [],
        }

        self.assertEqual(
            tts_handler.resolve_service_base_url(settings, "Kokoro"),
            "http://saved.example:8880",
        )
        settings["use_external_server"] = True
        self.assertEqual(
            tts_handler.resolve_service_base_url(settings, "Kokoro"),
            "http://session.example:9999",
        )

    def test_local_service_preserves_discovered_catalogue_and_request_schema(self):
        settings = {
            "provider_configs": [
                {
                    "id": "kokoro",
                    "name": "Kokoro",
                    "api_base": "http://kokoro.example:8880",
                    "models": ["kokoro-v1"],
                    "voices": ["af_heart", "bf_alice"],
                    "default_model": "kokoro-v1",
                    "default_voice": "bf_alice",
                    "adapter": "generic_json",
                    "speech_path": "/generate",
                    "request_fields": {"text": "text", "voice": "voice"},
                    "request_defaults": {"format": "wav"},
                }
            ]
        }
        service = next(
            item
            for item in tts_handler.get_service_configs(settings)
            if item["id"] == "kokoro"
        )
        self.assertEqual(["kokoro-v1"], service["models"])
        self.assertEqual(["af_heart", "bf_alice"], service["voices"])
        self.assertEqual("bf_alice", service["default_voice"])
        self.assertEqual("/generate", service["speech_path"])
        self.assertEqual({"format": "wav"}, service["request_defaults"])

    def test_kokoro_voice_language_inference(self):
        self.assertEqual(tts_handler.infer_kokoro_voice_language_code("af_heart"), "en")
        self.assertEqual(
            tts_handler.infer_kokoro_voice_language_code("bf_alice"), "en-gb"
        )
        self.assertEqual(tts_handler.infer_kokoro_voice_language_code("jf_alpha"), "ja")
        self.assertEqual(tts_handler.infer_kokoro_voice_language_code("martin"), "de")
        self.assertEqual(tts_handler.infer_kokoro_voice_language_code("alloy"), "en")
        self.assertEqual(
            tts_handler.infer_kokoro_voice_language_code("af_heart(0.7)+am_echo(0.3)"),
            "en",
        )
        self.assertEqual(
            tts_handler.infer_kokoro_voice_language_code("af_heart+jf_alpha"),
            "",
        )

    def test_fishs2_payload_uses_nested_request_options_and_ignores_legacy_keys(self):
        payload = tts_handler._build_fishs2_payload(
            "Hello",
            {
                "xtts_model": "fishs2",
                "speaker": "demo-voice",
                "speed": 1.25,
                "fishs2_temperature": 1.8,
                "fishs2_top_p": 0.65,
                "fishs2_max_new_tokens": 1024,
                "fishs2_top_k": 40,
                "fishs2_min_tokens_before_end": 4,
                "fishs2_n_threads": 8,
                "fishs2_verbose": "false",
                "fishs2_chunk_length": 240,
                "fishs2_latency": "normal",
                "fishs2_normalize": False,
                "fishs2_prosody_volume": 3.5,
                "fishs2_normalize_loudness": False,
            },
        )

        self.assertEqual(payload["model"], "fishaudio/s2-pro")
        self.assertEqual(payload["voice"], "demo-voice")
        self.assertEqual(
            payload["fishs2"],
            {
                "temperature": 1.8,
                "top_p": 0.65,
                "max_new_tokens": 1024,
                "top_k": 40,
                "min_tokens_before_end": 4,
                "n_threads": 8,
                "verbose": False,
            },
        )
        self.assertEqual(
            set(payload), {"model", "input", "voice", "response_format", "fishs2"}
        )
        self.assertEqual(payload["input"], "Hello")

    def test_fishs2_payload_omits_absent_and_null_optional_options(self):
        absent_payload = tts_handler._build_fishs2_payload("Hello", {})
        null_payload = tts_handler._build_fishs2_payload(
            "Hello",
            {
                "fishs2_max_new_tokens": None,
                "fishs2_top_k": None,
                "fishs2_min_tokens_before_end": None,
                "fishs2_n_threads": None,
                "fishs2_verbose": None,
            },
        )

        expected = {
            "temperature": tts_handler.FISHS2_DEFAULT_TEMPERATURE,
            "top_p": tts_handler.FISHS2_DEFAULT_TOP_P,
        }
        self.assertEqual(absent_payload["fishs2"], expected)
        self.assertEqual(null_payload["fishs2"], expected)

    def test_fishs2_payload_clamps_nested_numeric_options(self):
        cases = (
            ("fishs2_temperature", -1.0, "temperature", 0.0),
            ("fishs2_temperature", 3.0, "temperature", 2.0),
            ("fishs2_top_p", -1.0, "top_p", 0.0),
            ("fishs2_top_p", 2.0, "top_p", 1.0),
            ("fishs2_max_new_tokens", 0, "max_new_tokens", 1),
            ("fishs2_max_new_tokens", 9000, "max_new_tokens", 8192),
            ("fishs2_top_k", -1, "top_k", 0),
            ("fishs2_top_k", 501, "top_k", 500),
            ("fishs2_min_tokens_before_end", -1, "min_tokens_before_end", 0),
            ("fishs2_min_tokens_before_end", 9000, "min_tokens_before_end", 8192),
            ("fishs2_n_threads", -1, "n_threads", 0),
            ("fishs2_n_threads", 513, "n_threads", 512),
        )
        for settings_key, value, option_key, expected in cases:
            with self.subTest(settings_key=settings_key, value=value):
                payload = tts_handler._build_fishs2_payload(
                    "Hello", {settings_key: value}
                )
                self.assertEqual(payload["fishs2"][option_key], expected)

    def test_fishs2_invalid_optional_budget_is_rejected_instead_of_becoming_one_token(self):
        for value in ("oops", True, 1.5, float("nan")):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "integer or unset"):
                tts_handler._build_fishs2_payload("Hello", {"fishs2_max_new_tokens": value})

    def test_fishs2_payload_compiles_inline_performance_and_respects_disabled_controls(self):
        transcript = "Keep this exact transcript, with literal [square] brackets."
        settings = {
            "generation_prompt": "Speak warmly.",
            "_performance": {
                "decision": "steer",
                "events": [
                    {"kind": "pause", "position": "after", "duration_ms": 750},
                    {"kind": "laugh", "position": "before"},
                ],
            },
            "performance_allow_vocalizations": False,
        }

        payload = tts_handler._build_fishs2_payload(transcript, settings)

        self.assertEqual(
            payload["input"],
            "[Speak warmly.]"
            + transcript
            + "[pause for approximately 750 milliseconds]",
        )
        self.assertNotIn("[laughing]", payload["input"])
        self.assertNotIn("instructions", payload)

        disabled_payload = tts_handler._build_fishs2_payload(
            transcript,
            {**settings, "generation_prompt": "", "performance_enabled": False},
        )
        self.assertEqual(disabled_payload["input"], transcript)

    def test_fishs2_model_catalog_collapses_compatibility_aliases(self):
        models = tts_handler.normalize_tts_model_catalog(
            "fishs2", ["fishs2", "fish-s2", "s2-pro", "fishaudio/s2-pro"]
        )
        self.assertEqual(["fishaudio/s2-pro"], models)

    def test_chatterbox_payload_construction(self):
        from unittest.mock import patch

        with patch("requests.post") as mock_post:
            mock_post.return_value.status_code = 200
            mock_post.return_value.content = b"fake audio content"

            tts_handler._request_chatterbox_audio(
                "Hello world",
                {
                    "xtts_model": "turbo",
                    "speaker": "test-voice",
                    "speed": 1.2,
                    "language": "pt-BR",
                    "chatterbox_temperature": 0.9,
                    "chatterbox_repetition_penalty": 1.5,
                    "chatterbox_min_p": 0.08,
                    "chatterbox_top_p": 0.8,
                    "chatterbox_top_k": 800,
                    "chatterbox_exaggeration": 0.4,
                    "chatterbox_cfg_weight": 0.7,
                    "chatterbox_norm_loudness": False,
                },
                "http://localhost:8040",
            )

            mock_post.assert_called_once()
            _called_args, called_kwargs = mock_post.call_args
            payload = called_kwargs["json"]
            self.assertEqual(payload["model"], "chatterbox-turbo")
            self.assertEqual(payload["input"], "Hello world")
            self.assertEqual(payload["voice"], "test-voice")
            self.assertEqual(payload["speed"], 1.2)
            self.assertEqual(payload["language"], "pt")
            self.assertEqual(payload["temperature"], 0.9)
            self.assertEqual(payload["repetition_penalty"], 1.5)
            self.assertEqual(payload["min_p"], 0.08)
            self.assertEqual(payload["top_p"], 0.8)
            self.assertEqual(payload["top_k"], 800)
            self.assertEqual(payload["exaggeration"], 0.4)
            self.assertEqual(payload["cfg_weight"], 0.7)
            self.assertFalse(payload["norm_loudness"])

        with patch("requests.post") as mock_post:
            mock_post.return_value.status_code = 200

            tts_handler._request_chatterbox_audio(
                "Bonjour",
                {
                    "xtts_model": "chatterbox-multilingual",
                    "language": "fr",
                },
                "http://localhost:8040",
            )

            mock_post.assert_called_once()
            _called_args, called_kwargs = mock_post.call_args
            payload = called_kwargs["json"]
            self.assertEqual(payload["model"], "chatterbox-multilingual")
            self.assertEqual(payload["input"], "Bonjour")
            self.assertIsNone(payload["voice"])
            self.assertEqual(payload["language"], "fr")
            # Fallbacks
            self.assertEqual(payload["temperature"], 0.8)
            self.assertEqual(payload["repetition_penalty"], 1.2)
            self.assertEqual(payload["min_p"], 0.05)
            self.assertEqual(payload["top_p"], 0.95)
            self.assertEqual(payload["top_k"], 1000)
            self.assertTrue(payload["norm_loudness"])

        with patch("requests.post") as mock_post:
            mock_post.return_value.status_code = 200
            tts_handler._request_chatterbox_audio(
                "Hello",
                {"xtts_model": "chatterbox-en", "language": "en"},
                "http://localhost:8040",
            )

        self.assertEqual(
            "chatterbox-en",
            mock_post.call_args.kwargs["json"]["model"],
        )

    def test_chatterbox_language_normalization_preserves_only_supported_base_codes(
        self,
    ):
        self.assertEqual(tts_handler.normalize_chatterbox_language_code("pt_br"), "pt")
        self.assertEqual(tts_handler.normalize_chatterbox_language_code("en-US"), "en")
        self.assertEqual(tts_handler.normalize_chatterbox_language_code("zh-CN"), "zh")
        self.assertEqual(
            tts_handler.normalize_chatterbox_language_code("vi-VN"), "vi-vn"
        )

    @pytest.mark.usefixtures("host_model_acquisition")
    def test_kobold_qwen_payload_construction(self):
        with patch("requests.post") as mock_post:
            mock_post.return_value.status_code = 200
            mock_post.return_value.content = b"fake audio content"

            tts_handler._request_kobold_qwen_audio(
                "Hello world",
                {
                    "xtts_model": "qwen3-tts",
                    "speaker": "reader-voice",
                    "speed": 0.9,
                },
                "http://localhost:8042",
            )

        mock_post.assert_called_once()
        self.assertEqual(
            mock_post.call_args.args[0], "http://localhost:8042/v1/audio/speech"
        )
        called_kwargs = mock_post.call_args.kwargs
        self.assertEqual(
            called_kwargs["headers"],
            {"Authorization": f"Bearer {tts_handler.XTTS_OPENAI_PLACEHOLDER_API_KEY}"},
        )
        self.assertEqual(
            called_kwargs["json"],
            {
                "model": "qwen3-tts",
                "input": "Hello world",
                "voice": "reader-voice",
                "speed": 0.9,
                "response_format": "wav",
            },
        )
        self.assertEqual(
            called_kwargs["timeout"],
            tts_handler.KOBOLD_QWEN_MODEL_PREPARATION_TIMEOUT_SECONDS,
        )

    def test_kobold_qwen_negotiates_streaming_batch_capabilities(self):
        response = Mock(status_code=200)
        response.json.return_value = {
            "batch_synthesis": {
                "supported": True,
                "streaming": True,
                "endpoint": "/v1/audio/speech/batch",
                "protocol": "ndjson-v1",
                "default_batch_size": 10,
                "max_batch_size": 32,
                "parallelism": 1,
            }
        }

        with patch("pandrator.logic.tts_handler.requests.get", return_value=response):
            capabilities = tts_handler.get_kobold_qwen_batch_capabilities("http://localhost:8042")

        self.assertTrue(capabilities["supported"])
        self.assertTrue(capabilities["streaming"])
        assert "protocol" in capabilities
        self.assertEqual("ndjson-v1", capabilities["protocol"])
        self.assertEqual(10, capabilities["default_batch_size"])
        self.assertEqual(32, capabilities["max_batch_size"])

    def test_kobold_qwen_nonfinite_batch_sizes_use_capability_fallback(self):
        for field in ("default_batch_size", "max_batch_size", "parallelism"):
            with self.subTest(field=field):
                response = requests.Response()
                response.status_code = 200
                response.headers["Content-Type"] = "application/json"
                # A syntactically valid JSON number exceeds the float range.
                response._content = (
                    '{"batch_synthesis":{"supported":true,"streaming":true,'
                    '"protocol":"ndjson-v1","' + field + '":1e309}}'
                ).encode()
                with patch.object(tts_handler.requests, "get", return_value=response):
                    capabilities = tts_handler.get_kobold_qwen_batch_capabilities(
                        "http://fixture.invalid", api_key="fixture-key",
                    )
                self.assertEqual(
                    {
                        "supported": False, "streaming": False,
                        "default_batch_size": 1, "max_batch_size": 1,
                    },
                    capabilities,
                )

    @pytest.mark.usefixtures("host_model_acquisition")
    def test_kobold_qwen_batch_stream_returns_completed_and_failed_items(self):
        response = MagicMock(status_code=200)
        response.__enter__.return_value = response
        response.iter_lines.return_value = [
            json.dumps(
                {
                    "type": "item",
                    "id": "first",
                    "status": "completed",
                    "response_format": "wav",
                    "audio_base64": base64.b64encode(b"wav-one").decode("ascii"),
                }
            ).encode("utf-8"),
            json.dumps(
                {
                    "type": "item",
                    "id": "second",
                    "status": "failed",
                    "error": {
                        "detail": "temporary failure",
                        "retryable": True,
                    },
                }
            ).encode("utf-8"),
            b'{"type":"batch","status":"partial"}',
        ]
        decoded = object()
        with (
            patch(
                "pandrator.logic.tts_handler.requests.post",
                return_value=response,
            ) as post,
            patch(
                "pandrator.logic.tts_handler._decode_audio_bytes",
                return_value=decoded,
            ),
        ):
            events = list(
                tts_handler._iter_kobold_qwen_batch_audio_http(
                    [
                        {
                            "id": "first",
                            "text": "First sentence.",
                            "settings": {
                                "service": "kobold_qwen",
                                "model": "Prebuilt Voices",
                                "voice": "Ryan",
                            },
                        },
                        {
                            "id": "second",
                            "text": "Second sentence.",
                            "settings": {
                                "service": "kobold_qwen",
                                "model": "Prebuilt Voices",
                                "voice": "Ryan",
                            },
                        },
                    ],
                    base_url="http://localhost:8042",
                )
            )

        self.assertEqual(["first", "second"], [event["id"] for event in events])
        self.assertIs(decoded, events[0]["audio"])
        failure = events[1]["error"]
        assert failure is not None
        self.assertEqual("temporary failure", failure["detail"])
        self.assertEqual(
            "http://localhost:8042/v1/audio/speech/batch",
            post.call_args.args[0],
        )
        self.assertEqual(
            ["first", "second"],
            [item["id"] for item in post.call_args.kwargs["json"]["items"]],
        )
        self.assertTrue(post.call_args.kwargs["stream"])

    @pytest.mark.usefixtures("host_model_acquisition")
    def test_kobold_qwen_forwards_generation_prompt_only_to_custom_voice(self):
        with patch("requests.post") as mock_post:
            mock_post.return_value.status_code = 200
            tts_handler._request_kobold_qwen_audio(
                "Hello world",
                {
                    "model": "Prebuilt Voices",
                    "voice": "Aiden",
                    "generation_prompt": "Sound excited but controlled.",
                },
                "http://localhost:8042",
            )
        self.assertEqual(
            "Sound excited but controlled.",
            mock_post.call_args.kwargs["json"]["instructions"],
        )

        with patch("requests.post") as mock_post:
            mock_post.return_value.status_code = 200
            tts_handler._request_kobold_qwen_audio(
                "Hello world",
                {
                    "model": "Voice Cloning",
                    "voice": "my-cloned-voice",
                    "generation_prompt": "This model cannot use the prompt.",
                },
                "http://localhost:8042",
            )
        self.assertNotIn("instructions", mock_post.call_args.kwargs["json"])

    def test_kobold_qwen_rejects_a_voice_from_the_wrong_model_catalogue(self):
        with self.assertRaisesRegex(ValueError, "pre-built"):
            tts_handler._request_kobold_qwen_audio(
                "Hello world",
                {"model": "Voice Cloning", "voice": "Ryan"},
                "http://localhost:8042",
            )

        with self.assertRaisesRegex(ValueError, "cloning reference"):
            tts_handler._request_kobold_qwen_audio(
                "Hello world",
                {"model": "Prebuilt Voices", "voice": "my-uploaded-voice"},
                "http://localhost:8042",
            )

    @pytest.mark.usefixtures("host_model_acquisition")
    def test_kobold_qwen_current_model_overrides_stale_legacy_alias(self):
        with patch("requests.post") as mock_post:
            mock_post.return_value.status_code = 200
            tts_handler._request_kobold_qwen_audio(
                "Hello world",
                {
                    "model": "Voice Cloning",
                    "xtts_model": "Prebuilt Voices",
                    "voice": "cloned-voice",
                },
                "http://localhost:8042",
            )

        self.assertEqual("Voice Cloning", mock_post.call_args.kwargs["json"]["model"])
        self.assertEqual("cloned-voice", mock_post.call_args.kwargs["json"]["voice"])

    def test_kobold_qwen_metadata_resolves_an_unselected_cloned_voice(self):
        settings = {
            "voice": "cloned-voice",
            "voice_metadata": {
                "Voice Cloning:cloned-voice": {
                    "id": "cloned-voice",
                    "type": "cloned",
                    "model": "Voice Cloning",
                }
            },
        }
        self.assertEqual(
            "Voice Cloning", tts_handler.resolve_kobold_qwen_model(settings)
        )

    def test_kobold_qwen_metadata_ignores_other_provider_catalogues(self):
        settings = {
            "voice": "Aiden",
            "provider_configs": [
                {
                    "id": "xtts",
                    "voice_metadata": {
                        "cloned:Aiden": {
                            "id": "Aiden",
                            "type": "cloned",
                            "model": "XTTS",
                        }
                    },
                }
            ],
        }
        self.assertEqual(
            "Prebuilt Voices",
            tts_handler.resolve_kobold_qwen_model(settings),
        )

    def test_kobold_qwen_metadata_tolerates_a_null_provider_collection(self):
        self.assertEqual(
            "Prebuilt Voices",
            tts_handler.resolve_kobold_qwen_model(
                {"voice": "Aiden", "provider_configs": None}
            ),
        )

    def test_kobold_qwen_catalogue_seeds_kobo_as_a_cloning_voice(self):
        with patch(
            "requests.get",
            side_effect=tts_handler.requests.exceptions.ConnectionError("offline"),
        ):
            catalogue = tts_handler.get_kobold_qwen_voice_catalog(
                "http://localhost:8042"
            )

        kobo = next(item for item in catalogue if item["id"] == "kobo")
        self.assertEqual(kobo["type"], "cloned")
        self.assertEqual(kobo["model"], "Voice Cloning")

    def test_silero_catalog_filters_installed_models_and_voices(self):
        models_response = Mock()
        models_response.json.return_value = {
            "data": [
                {"id": "v5_cis_base_nostress", "status": {"installed": True}},
                {"id": "v5_cis_ext", "status": {"installed": False}},
            ]
        }
        models_response.raise_for_status.return_value = None
        voices_response = Mock()
        voices_response.json.return_value = {
            "data": [{"id": "ukr_igor", "language": "ukr", "available": True}]
        }
        voices_response.raise_for_status.return_value = None

        with patch(
            "pandrator.logic.tts_handler.requests.get",
            side_effect=[models_response, voices_response],
        ) as get:
            self.assertEqual(
                tts_handler.get_silero_models("http://silero", installed_only=True),
                ["v5_cis_base_nostress"],
            )
            self.assertEqual(
                tts_handler.get_silero_speakers(
                    "http://silero",
                    model="v5_cis_base_nostress",
                    language="uk",
                ),
                ["ukr_igor"],
            )

        self.assertEqual(get.call_args_list[1].kwargs["params"]["language"], "ukr")

    def test_silero_generation_uses_stateless_speech_contract(self):
        response = Mock()
        response.raise_for_status.return_value = None
        decoded = object()
        with (
            patch(
                "pandrator.logic.tts_handler.requests.post", return_value=response
            ) as post,
            patch(
                "pandrator.logic.tts_handler._decode_audio_response",
                return_value=decoded,
            ),
        ):
            result = tts_handler.text_to_audio(
                "Привіт, світе!",
                {
                    "service": "Silero",
                    "xtts_model": "v5_cis_base_nostress",
                    "speaker": "ukr_igor",
                    "language": "uk",
                    "speed": 1.1,
                    "silero_sample_rate": 24000,
                    "silero_stress_mode": "auto",
                },
                silero_base_url="http://silero",
                max_attempts=1,
            )

        self.assertIs(result, decoded)
        self.assertEqual(post.call_args.args[0], "http://silero/v1/audio/speech")
        self.assertEqual(
            post.call_args.kwargs["json"],
            {
                "model": "v5_cis_base_nostress",
                "input": "Привіт, світе!",
                "voice": "ukr_igor",
                "language": "ukr",
                "response_format": "wav",
                "speed": 1.1,
                "sample_rate": 24000,
                "stress_mode": "auto",
            },
        )

    def test_tts_payload_collapses_visual_line_breaks_and_whitespace(self):
        response = Mock()
        response.raise_for_status.return_value = None
        with (
            patch(
                "pandrator.logic.tts_handler.requests.post", return_value=response
            ) as post,
            patch(
                "pandrator.logic.tts_handler._decode_audio_response",
                return_value=object(),
            ),
        ):
            tts_handler.text_to_audio(
                "Visually wrapped\n  but spoken\tcontinuously.",
                {
                    "service": "Silero",
                    "silero_model": "v3_en",
                    "speaker": "en_0",
                    "language": "en",
                },
                silero_base_url="http://silero",
                max_attempts=1,
            )

        self.assertEqual("v3_en", post.call_args.kwargs["json"]["model"])
        self.assertEqual(
            post.call_args.kwargs["json"]["input"],
            "Visually wrapped but spoken continuously.",
        )

    def test_tts_generation_retries_transient_http_failures_with_backoff(self):
        transient = Mock(status_code=503, headers={}, text="temporarily unavailable")
        transient.raise_for_status.side_effect = (
            tts_handler.requests.exceptions.HTTPError(
                "503 unavailable", response=transient
            )
        )
        success = Mock(status_code=200, headers={"Content-Type": "audio/wav"}, text="")
        success.raise_for_status.return_value = None
        cancel_event = Mock()
        cancel_event.is_set.return_value = False
        cancel_event.wait.return_value = False
        decoded = object()

        with (
            patch(
                "pandrator.logic.tts_handler.requests.post",
                side_effect=[transient, success],
            ) as post,
            patch(
                "pandrator.logic.tts_handler._decode_audio_response",
                return_value=decoded,
            ),
        ):
            result = tts_handler.text_to_audio(
                "Retry me",
                {
                    "service": "Silero",
                    "silero_model": "v3_en",
                    "speaker": "en_0",
                    "language": "en",
                },
                max_attempts=3,
                cancel_event=cancel_event,
            )

        self.assertIs(decoded, result)
        self.assertEqual(2, post.call_count)
        self.assertEqual("v3_en", post.call_args.kwargs["json"]["model"])
        retry_delay = cancel_event.wait.call_args.args[0]
        self.assertGreaterEqual(retry_delay, 0.4)
        self.assertLessEqual(retry_delay, 0.6)

    def test_tts_generation_does_not_retry_invalid_http_requests(self):
        rejected = Mock(status_code=400, headers={}, text="invalid voice")
        rejected.raise_for_status.side_effect = (
            tts_handler.requests.exceptions.HTTPError("400 invalid", response=rejected)
        )

        with (
            patch("pandrator.logic.tts_handler.requests.post", return_value=rejected) as post,
            self.assertRaisesRegex(tts_handler.TtsGenerationError, "HTTP 400.*invalid voice"),
        ):
            tts_handler.text_to_audio(
                "Do not retry",
                {
                    "service": "Silero",
                    "silero_model": "v3_en",
                    "speaker": "missing",
                    "language": "en",
                },
                max_attempts=5,
            )

        self.assertEqual(1, post.call_count)
        self.assertEqual("v3_en", post.call_args.kwargs["json"]["model"])

    def test_vertex_rate_limit_uses_capacity_aware_backoff(self):
        limited = Mock(status_code=429, headers={}, text="resource exhausted")
        limited.raise_for_status.side_effect = (
            tts_handler.requests.exceptions.HTTPError(
                "429 resource exhausted", response=limited
            )
        )
        success = Mock(status_code=200, headers={"Content-Type": "audio/wav"}, text="")
        success.raise_for_status.return_value = None
        cancel_event = Mock()
        cancel_event.is_set.return_value = False
        cancel_event.wait.return_value = False
        decoded = object()

        with (
            patch(
                "pandrator.logic.tts_handler._request_vertex_ai_audio",
                side_effect=[limited, success],
            ),
            patch(
                "pandrator.logic.tts_handler._decode_audio_response",
                return_value=decoded,
            ),
        ):
            result = tts_handler.text_to_audio(
                "Und wir stellen fest",
                {"service": tts_handler.VERTEX_SERVICE},
                max_attempts=3,
                cancel_event=cancel_event,
            )

        self.assertIs(decoded, result)
        retry_delay = cancel_event.wait.call_args.args[0]
        self.assertGreaterEqual(retry_delay, 4.0)
        self.assertLessEqual(retry_delay, 6.0)

    def test_qwen_service_recovery_does_not_consume_synthesis_budget(self):
        success = Mock(status_code=200, headers={"Content-Type": "audio/wav"}, text="")
        success.raise_for_status.return_value = None
        decoded = object()
        recovery_updates = []

        with (
            patch(
                "pandrator.logic.tts_handler._request_kobold_qwen_audio",
                side_effect=[
                    tts_handler.requests.exceptions.ConnectionError("manager restart"),
                    success,
                ],
            ) as request_audio,
            patch(
                "pandrator.logic.tts_handler._wait_for_kobold_qwen_recovery",
                return_value=True,
            ) as wait_for_recovery,
            patch(
                "pandrator.logic.tts_handler._decode_audio_response",
                return_value=decoded,
            ),
        ):
            result = tts_handler.text_to_audio(
                "Retry after service recovery",
                {
                    "service": "Qwen3 TTS",
                    "model": "Voice Cloning",
                    "voice": "narrator",
                },
                max_attempts=1,
                recovery_callback=lambda cycle, total, timeout: recovery_updates.append(
                    (cycle, total, timeout)
                ),
            )

        self.assertIs(decoded, result)
        self.assertEqual(2, request_audio.call_count)
        wait_for_recovery.assert_called_once()
        self.assertEqual([(1, 3, 90.0)], recovery_updates)

    def test_qwen_zero_recovery_cycles_preserves_synthesis_budget(self):
        for recovery_cycles in (0, "0"):
            with (
                self.subTest(recovery_cycles=recovery_cycles),
                patch(
                    "pandrator.logic.tts_handler._request_kobold_qwen_audio",
                    side_effect=requests.exceptions.ConnectionError("service unavailable"),
                ) as request_audio,
                patch("pandrator.logic.tts_handler._wait_for_kobold_qwen_recovery") as recover,
                patch("pandrator.logic.tts_handler.wait_for_retry", return_value=True) as wait,
                self.assertRaises(tts_handler.TtsGenerationError),
            ):
                tts_handler.text_to_audio(
                    "Recovery disabled",
                    {
                        "service": "Qwen3 TTS",
                        "model": "Voice Cloning",
                        "voice": "narrator",
                        "service_recovery_cycles": recovery_cycles,
                    },
                    max_attempts=2,
                )
                self.assertEqual(2, request_audio.call_count)
                recover.assert_not_called()
                wait.assert_called_once()

    def test_qwen_invalid_voice_response_is_not_treated_as_recovery(self):
        rejected = Mock(
            status_code=422, headers={}, text="voice reference not installed"
        )
        rejected.raise_for_status.side_effect = (
            tts_handler.requests.exceptions.HTTPError(
                "422 invalid voice",
                response=rejected,
            )
        )

        with (
            patch(
                "pandrator.logic.tts_handler._request_kobold_qwen_audio",
                return_value=rejected,
            ) as request_audio,
            patch(
                "pandrator.logic.tts_handler._wait_for_kobold_qwen_recovery"
            ) as wait_for_recovery,
            self.assertRaisesRegex(
                tts_handler.TtsGenerationError, "HTTP 422.*voice reference not installed"
            ),
        ):
            tts_handler.text_to_audio(
                "Do not silently fall back",
                {
                    "service": "Qwen3 TTS",
                    "model": "Voice Cloning",
                    "voice": "missing",
                },
                max_attempts=5,
            )

        self.assertEqual(1, request_audio.call_count)
        wait_for_recovery.assert_not_called()

    def test_audio_cpp_contract_errors_stop_after_one_attempt_and_keep_explanation(self):
        for explanation in (
            "unsupported FireRedTTS3 Base language tag: de",
            "VoxCPM2 C++ session requires speaker reference audio, not a cached voice id",
            "unknown FireRedTTS3 Base request option: max_tokens",
            "BreezeTTS clone requires reference_text",
            "Fish Audio S2 reference audio requires reference_text option",
            "Supertonic unicode indexer has no entry for codepoint 8222",
        ):
            with self.subTest(explanation=explanation):
                response = tts_handler.requests.Response()
                response.status_code = 500
                response._content = json.dumps({"error": {"message": explanation}}).encode()
                response.url = "http://127.0.0.1:8060/v1/audio/speech"
                with (
                    patch(
                        "pandrator.logic.tts_handler._request_openai_compatible_audio",
                        return_value=response,
                    ) as request,
                    patch("pandrator.logic.tts_handler.wait_for_retry") as wait,
                    self.assertRaises(tts_handler.TtsGenerationError) as caught,
                ):
                    tts_handler.text_to_audio(
                        "Test.", {"service": "audio.cpp", "model": "voxcpm2_q8_0"},
                        max_attempts=5,
                    )
                self.assertIn(explanation, str(caught.exception))
                self.assertIn("audio.cpp / voxcpm2_q8_0, HTTP 500", str(caught.exception))
                self.assertEqual(1, request.call_count)
                wait.assert_not_called()

    @staticmethod
    def _audio_cpp_failure(message, status=500):
        response = tts_handler.requests.Response()
        response.status_code = status
        response._content = json.dumps({"error": {"message": message}}).encode()
        response.url = "http://127.0.0.1:8060/v1/audio/speech"
        return response

    def _speak_audio_cpp(self, answers, *, model="higgs_audio_tts_4b_q8_0", **options):
        """Run one synthesis; returns (audio or error, requests, delays, unloads)."""
        delays: list[float] = []

        def wait(delay, _cancel):
            delays.append(delay)
            return True

        with (
            patch(
                "pandrator.logic.tts_handler._request_openai_compatible_audio",
                side_effect=answers,
            ) as request,
            patch("pandrator.logic.tts_handler.wait_for_retry", side_effect=wait),
            patch("pandrator.logic.tts_handler._release_audio_cpp_models") as unload,
            patch("pandrator.logic.tts_handler._decode_audio_response", return_value="audio"),
        ):
            try:
                outcome = tts_handler.text_to_audio(
                    "Test.", {"service": "audio.cpp", "model": model}, **options
                )
            except tts_handler.TtsGenerationError as error:
                outcome = error
        return outcome, request.call_count, delays, unload.call_count

    def test_audio_cpp_unlucky_draw_gets_three_attempts_a_second_apart(self):
        said = "Higgs Audio reached max_tokens before an audio end token"
        outcome, requests_made, delays, unloads = self._speak_audio_cpp(
            [self._audio_cpp_failure(said)] * 10
        )
        self.assertEqual((3, [1.0, 1.0], 0), (requests_made, delays, unloads))
        self.assertEqual(
            "Higgs Audio v3 TTS did not find the end of this passage in three attempts. "
            "Try a shorter passage, another reference recording or another model. "
            f"The speech service said: {said}",
            str(outcome),
        )
        self.assertFalse(outcome.retryable)
        outcome, requests_made, _delays, _unloads = self._speak_audio_cpp(
            [self._audio_cpp_failure(said)] * 10, max_attempts=2
        )
        self.assertEqual(2, requests_made)
        self.assertIn("in two attempts.", str(outcome))

    def test_another_services_full_card_does_not_unload_audio_cpp(self):
        # Its settings may still hold the address of an audio.cpp server.
        settings = {
            "service": "Silero",
            "xtts_model": "v5_cis_base_nostress",
            "speaker": "ukr_igor",
            "language": "uk",
            "audio_cpp_base_url": "http://127.0.0.1:8060",
        }
        with (
            patch(
                "pandrator.logic.tts_handler._native_speech_http.post_prepared_speech",
                return_value=self._audio_cpp_failure("CUDA out of memory"),
            ) as request,
            patch("pandrator.logic.tts_handler.wait_for_retry", return_value=True),
            patch("pandrator.logic.tts_handler._release_audio_cpp_models") as unload,
            self.assertRaises(tts_handler.TtsGenerationError),
        ):
            tts_handler.text_to_audio(
                "Test.", settings, max_attempts=2, _audio_cpp_lock_held=True
            )
        self.assertEqual(2, request.call_count)
        unload.assert_not_called()

    def test_audio_cpp_out_of_memory_unloads_once_then_says_so(self):
        said = "failed to allocate MOSS-TTS-Local backbone step graph"
        failure = self._audio_cpp_failure(said)
        outcome, requests_made, delays, unloads = self._speak_audio_cpp([failure] * 10)
        self.assertEqual((2, [1.0], 1), (requests_made, delays, unloads))
        self.assertIn(
            "This computer's graphics card does not have enough free memory for "
            "Higgs Audio v3 TTS.",
            str(outcome),
        )
        self.assertIn(said, str(outcome))
        self.assertFalse(outcome.retryable)

        success = tts_handler.requests.Response()
        success.status_code = 200
        outcome, requests_made, _delays, unloads = self._speak_audio_cpp([failure, success])
        self.assertEqual(("audio", 2, 1), (outcome, requests_made, unloads))

        outcome, requests_made, _delays, unloads = self._speak_audio_cpp(
            [failure] * 10, max_attempts=1
        )
        self.assertEqual((1, 0), (requests_made, unloads))
        self.assertIn("enough free memory", str(outcome))

    def test_audio_cpp_other_errors_get_ten_attempts_with_short_pauses(self):
        outcome, requests_made, delays, unloads = self._speak_audio_cpp(
            [self._audio_cpp_failure("something went wrong")] * 10
        )
        self.assertEqual((10, 9, 0), (requests_made, len(delays), unloads))
        self.assertLessEqual(max(delays), 10.0)
        self.assertGreater(delays[-1], 8.0)
        self.assertIn("after 10 attempt(s): something went wrong", str(outcome))
        self.assertTrue(outcome.retryable)

    def test_audio_cpp_that_does_not_answer_still_waits_longer(self):
        _outcome, requests_made, delays, _unloads = self._speak_audio_cpp(
            [tts_handler.requests.exceptions.ConnectionError("refused")] * 10
        )
        self.assertEqual(10, requests_made)
        self.assertGreater(max(delays), 30.0)

    def test_tts_exhausted_transient_errors_preserve_last_provider_explanation(self):
        response = tts_handler.requests.Response()
        response.status_code = 503
        response._content = b'{"error":{"message":"All models are busy"},"request":"private prompt"}'
        with (
            patch("pandrator.logic.tts_handler.requests.post", return_value=response) as request,
            patch("pandrator.logic.tts_handler.wait_for_retry", return_value=True) as wait,
            self.assertRaises(tts_handler.TtsGenerationError) as caught,
        ):
            tts_handler.text_to_audio("Test.", {"service": "Silero"}, max_attempts=2)
        self.assertEqual(2, request.call_count)
        self.assertEqual(1, wait.call_count)
        self.assertIn("HTTP 503", str(caught.exception))
        self.assertIn("All models are busy", str(caught.exception))
        self.assertNotIn("private prompt", str(caught.exception))

    def test_tts_configuration_failure_is_reported_without_retry(self):
        with (
            patch(
                "pandrator.logic.tts_handler._request_openai_compatible_audio",
                side_effect=ValueError("A reviewed reference transcript is required."),
            ) as request,
            self.assertRaisesRegex(tts_handler.TtsGenerationError, "reviewed reference transcript"),
        ):
            tts_handler.text_to_audio("Test.", {"service": "audio.cpp"}, max_attempts=5)
        self.assertEqual(1, request.call_count)

    def test_tts_cancellation_still_returns_no_audio(self):
        event = threading.Event()
        event.set()
        with patch("pandrator.logic.tts_handler.requests.post") as request:
            result = tts_handler.text_to_audio("Test.", {"service": "Silero"}, cancel_event=event)
        self.assertIsNone(result)
        request.assert_not_called()

    def test_provider_voice_delete_uses_only_voice_routes(self):
        unsupported = Mock(status_code=405, text="method not allowed")
        deleted = Mock(status_code=200, text="ok")
        with patch(
            "pandrator.logic.tts_handler.requests.delete",
            side_effect=[unsupported, deleted],
        ) as request_delete:
            result = tts_handler.delete_speaker_voice(
                "pandrator-narrator-123",
                base_url="http://provider.example/v1",
                service="Qwen3 TTS",
            )

        self.assertTrue(result)
        called_urls = [call.args[0] for call in request_delete.call_args_list]
        self.assertEqual(
            [
                "http://provider.example/v1/audio/voices/pandrator-narrator-123",
                "http://provider.example/v1/voices/pandrator-narrator-123",
            ],
            called_urls,
        )
        self.assertFalse(any("/files/" in url for url in called_urls))

    def test_provider_voice_delete_treats_verified_absence_as_success(self):
        missing = Mock(status_code=404, text="missing")
        catalogue = Mock(status_code=200)
        catalogue.json.return_value = {"data": [{"id": "another-voice"}]}
        with (
            patch(
                "pandrator.logic.tts_handler.requests.delete",
                side_effect=[missing, missing],
            ),
            patch(
                "pandrator.logic.tts_handler.requests.get",
                return_value=catalogue,
            ),
        ):
            result = tts_handler.delete_speaker_voice(
                "already-gone",
                base_url="http://provider.example/v1",
                service="Chatterbox",
            )

        self.assertFalse(result)

    def test_provider_voice_delete_rejects_unsafe_ids_before_request(self):
        with (
            patch("pandrator.logic.tts_handler.requests.delete") as request_delete,
            self.assertRaisesRegex(ValueError, "not safe"),
        ):
            tts_handler.delete_speaker_voice(
                "../other-voice",
                base_url="http://provider.example/v1",
                service="XTTS",
            )
        request_delete.assert_not_called()


if __name__ == "__main__":
    unittest.main()
