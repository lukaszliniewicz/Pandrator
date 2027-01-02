import inspect
import json
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from pandrator.logic import tts_handler
from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.http.domain_blueprints import DOMAIN_ORDER, route_domain
from pandrator.web.jobs.job_registry import JobHandlerRegistry, JobPayloadContract
from pandrator.web.providers.tts_catalogue_projection import _audio_cpp_static_model_catalog
from pandrator.web.providers.tts_providers import (
    TtsCapabilities,
    TtsHealth,
    TtsProviderAdapter,
    TtsProviderConfigurationError,
    TtsProviderError,
    TtsProviderRegistry,
    TtsRetryPolicy,
)


def test_generation_snapshot_leaf_preserves_workspace_exports_and_import_order():
    script = """
import importlib
import sys

first = importlib.import_module(sys.argv[1])
if sys.argv[1] == 'pandrator.web.plans.generation_performance_snapshot':
    assert 'pandrator.web.plans.speech_plan_workspace' not in sys.modules
    assert 'pandrator.web.plans.generation_audio_identity' not in sys.modules
    assert 'pandrator.web.plans.performance_plans' not in sys.modules
from pandrator.web.plans import generation_performance_snapshot as leaf
from pandrator.web.plans import speech_plan_workspace
from pandrator.web.plans import generation_audio_identity
from pandrator.web.plans import speech_plan_context
assert hasattr(speech_plan_workspace, 'freeze_speech_snapshot')
assert hasattr(speech_plan_context, 'plan_signature')
assert leaf.frozen_semantic_contexts({}) == {}
try:
    leaf.frozen_semantic_contexts({'semantic_context_snapshot': {'schema_version': 2}})
except ValueError as error:
    assert str(error) == 'Unsupported semantic context snapshot. Start a new generation run.'
else:
    raise AssertionError('Unsupported snapshot version accepted')
"""
    for first in (
        "pandrator.web.plans.generation_performance_snapshot",
        "pandrator.web.plans.speech_plan_workspace",
        "pandrator.web.plans.generation_audio_identity",
    ):
        subprocess.run([sys.executable, "-c", script, first], check=True, timeout=30)


def test_provider_contracts_import_without_provider_runtime():
    script = """
import sys
from typing import get_type_hints
from pandrator.web.providers import tts_provider_contracts as contracts

assert contracts.TtsHealth(True, False).reason == ""
error = contracts.TtsProviderConfigurationError("XTTS", "synthesis", "invalid voice")
assert isinstance(error, contracts.TtsProviderError)
assert error.service_id == "xtts" and not error.retryable
assert contracts.TtsRetryPolicy.from_settings({"max_attempts": 100}).max_attempts == 20
assert get_type_hints(contracts.TtsBatchResult)["error"] == contracts.TtsProviderError | None
for module in (
    "pandrator.web.providers.tts_providers", "pandrator.logic.tts_handler",
    "pandrator.web.db.database", "pandrator.web.credentials.credentials", "requests",
):
    assert module not in sys.modules, module

from pandrator.web.providers import tts_providers as facade
for name in (
    "TtsHealth", "TtsCapabilities", "TtsBatchItem", "TtsBatchResult",
    "TtsRetryPolicy", "TtsProviderError", "TtsProviderConfigurationError",
    "TtsProviderAdapter",
):
    assert getattr(facade, name) is getattr(contracts, name), name
assert isinstance(facade.LegacyTtsAdapter("xtts"), contracts.TtsProviderAdapter)
"""
    subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        timeout=30,
    )


class BackendArchitectureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.app = create_app(
            data_root=cls.temporary.name,
            testing=True,
            bootstrap_tokens=BootstrapTokenStore(),
        )

    @classmethod
    def tearDownClass(cls):
        cls.app.extensions["pandrator"]["database"].dispose()
        cls.temporary.cleanup()

    def test_application_factory_is_composition_only(self):
        source = inspect.getsource(create_app)
        self.assertLess(len(source.splitlines()), 100)
        self.assertNotIn("@app.", source)
        self.assertIn("ApplicationServices.build", source)
        self.assertIn("register_routes", source)

    def test_route_contract_is_partitioned_without_losing_rules(self):
        rules = list(self.app.url_map.iter_rules())
        self.assertEqual(443, len(rules))
        self.assertEqual(
            437,
            sum(rule.rule.startswith("/api/") for rule in rules),
        )
        self.assertTrue(
            {
                "/api/v1/sessions/<session_id>/sources/align-subtitles",
                "/api/v1/sessions/<session_id>/sources/adopt-subtitles",
                "/api/v1/sessions/<session_id>/generation-plan/revisions",
                "/api/v1/sessions/<session_id>/generation-plan/topology/batch",
                "/api/v1/sessions/<session_id>/generation-plan/history",
                "/api/v1/sessions/<session_id>/generation-plan/repair-batches/<batch_id>",
                "/api/v1/sessions/<session_id>/generation-plan/repair-batches/<batch_id>/undo",
                "/api/v1/services/models/catalogue",
                "/api/v1/voice-catalog",
                "/api/v1/voice-catalog/capabilities",
                "/api/v1/voice-catalog/metadata",
                "/api/v1/voice-collections",
                "/api/v1/voice-collections/<collection_id>",
                "/api/v1/project-folders",
                "/api/v1/project-folders/<folder_id>",
                "/api/v1/project-folders/<folder_id>/projects",
                "/api/v1/sessions/<session_id>/project-folders",
                "/api/v1/translation-projects/<project_id>",
                "/api/v1/voices/<voice_id>/samples/from-artifact",
                "/api/v1/translation-project-operations/<operation_id>/exports/manifest",
                "/api/v1/translation-project-operations/<operation_id>/exports/bundle",
                "/api/v1/sessions/<session_id>/subtitles/<stage>/passage-review",
                "/api/v1/sessions/<session_id>/subtitles/<stage>/rows",
                "/api/v1/sessions/<session_id>/subtitles/<stage>/layout",
                "/api/v1/artifacts/<artifact_id>/video-preview",
                "/api/v1/sessions/<session_id>/generation-admissions",
                "/api/v1/generation-runs/<run_id>",
                "/api/v1/sessions/<session_id>/speech-plan/selection-batch",
                "/api/v1/sessions/<session_id>/speech-plan/selection-batch-preview",
                "/api/v1/sessions/<session_id>/purge-inspections",
                "/api/v1/sessions/<session_id>/purge-admissions",
                "/api/v1/purge-inspections/<job_id>",
                "/api/v1/sessions/<session_id>/comparison-exports",
                "/api/v1/voices/design/google",
                "/api/v1/requests/<idempotency_key>",
            }.issubset({rule.rule for rule in rules})
        )
        self.assertEqual(set(DOMAIN_ORDER), set(self.app.blueprints))
        self.assertEqual("library", route_domain("/api/v1/voice-catalog"))
        self.assertEqual("library", route_domain("/api/v1/voice-collections"))
        self.assertEqual("sessions", route_domain("/api/v1/project-folders"))
        for rule in rules:
            if rule.endpoint == "static":
                continue
            expected_domain = route_domain(rule.rule)
            self.assertEqual(
                expected_domain,
                rule.endpoint.split(".", 1)[0],
                rule.rule,
            )

    def test_runtime_routes_cover_every_openapi_operation(self):
        runtime_operations = {
            (re.sub(r"<[^>]+>", "{}", rule.rule), method.lower())
            for rule in self.app.url_map.iter_rules()
            for method in rule.methods
            if method not in {"HEAD", "OPTIONS"}
        }
        document = self.app.test_client().get("/api/v1/openapi.json").get_json()
        for path, operations in document["paths"].items():
            for method in operations:
                normalized_path = re.sub(r"{[^}]+}", "{}", path)
                self.assertIn(
                    (normalized_path, method.lower()),
                    runtime_operations,
                )

    def test_timing_repair_operation_matches_the_runtime_mutation_contract(self):
        root = Path(__file__).resolve().parents[1]
        document = json.loads((root / "openapi.json").read_text(encoding="utf-8"))
        operation = document["paths"]["/api/v1/generation-runs/{runId}/repair-timing"]["post"]
        self.assertEqual("repairGenerationTiming", operation["operationId"])
        self.assertEqual(["app.read", "app.run"], operation["x-required-scopes"])
        self.assertIn({"nativeOAuth": ["app.read", "app.run"]}, operation["security"])
        parameters = {item["name"]: item for item in operation["parameters"]}
        self.assertEqual(
            ("path", True),
            (parameters["runId"]["in"], parameters["runId"]["required"]),
        )
        self.assertFalse(parameters["Idempotency-Key"]["required"])
        body = operation["requestBody"]
        self.assertFalse(body["required"])
        schema = body["content"]["application/json"]["schema"]
        self.assertEqual(
            "#/components/schemas/GenerationTimingRepairRequest",
            schema["$ref"],
        )
        request_schema = document["components"]["schemas"]["GenerationTimingRepairRequest"]
        self.assertFalse(request_schema["additionalProperties"])
        self.assertEqual(["preview"], list(request_schema["properties"]))
        self.assertIs(False, request_schema["properties"]["preview"]["default"])
        receipt_reference = {"$ref": "#/components/schemas/GenerationTimingRepairReceipt"}
        for status in ("200", "202"):
            self.assertEqual(
                receipt_reference,
                operation["responses"][status]["content"]["application/json"]["schema"],
            )
        receipt = document["components"]["schemas"]["GenerationTimingRepairReceipt"]
        self.assertEqual(
            ["job_id", "generation_run_id", "session_id", "status", "reused_job"],
            receipt["required"],
        )
        # The preview is a job now: its candidates are the job result, not an
        # HTTP response body.
        self.assertNotIn("GenerationTimingRepairPreview", document["components"]["schemas"])
        client = (root / "web/src/lib/api.generated.ts").read_text(encoding="utf-8")
        self.assertIn('"/api/v1/generation-runs/{runId}/repair-timing": {', client)
        self.assertIn("repairGenerationTiming", client)

    def test_generation_postpasses_keep_original_facade_and_argument_identity(self):
        handlers = self.app.extensions["pandrator"]["workflow_handlers"]
        progress, cancel = lambda *_args: None, threading.Event()
        run_id = "controlled-run"
        for method, target in (
            (
                "_repair_early_generation_blocks",
                "pandrator.web.repair.voiceover_repair.repair_early_blocks",
            ),
            (
                "_regroup_generation_blocks",
                "pandrator.web.repair.voiceover_regroup.repair_regroup_blocks",
            ),
        ):
            with self.subTest(method=method), patch(target) as postpass:
                expected = {"unchanged": []}
                postpass.return_value = expected
                self.assertIs(expected, getattr(handlers, method)(run_id, progress, cancel))
                postpass.assert_called_once()
                self.assertEqual({}, postpass.call_args.kwargs)
                for original, sent in zip(
                    (handlers, run_id, progress, cancel), postpass.call_args.args, strict=True
                ):
                    self.assertIs(original, sent)

    def test_extension_mapping_uses_the_composed_service_instances(self):
        extension = self.app.extensions["pandrator"]
        services = extension["services"]
        self.assertIs(services.database, extension["database"])
        self.assertIs(services.workflow_handlers, extension["workflow_handlers"])
        self.assertIs(services.tts_providers, extension["tts_providers"])
        self.assertIs(
            services.tts_providers,
            services.workflow_handlers.tts_providers,
        )

    def test_workflow_job_registry_has_domain_ownership_and_late_binding(self):
        handlers = self.app.extensions["pandrator"]["workflow_handlers"]
        registry = handlers.handler_registry
        self.assertEqual(49, len(registry))
        self.assertIn("generation.admit", registry)
        self.assertIn("outputs.refresh", registry)
        self.assertIn("voice.google_design", registry)
        self.assertIn("translation_project.create", registry)
        self.assertEqual(
            {
                "delivery",
                "generation",
                "maintenance",
                "media_edit",
                "projects",
                "source",
                "sounds",
                "system",
                "text",
                "transcription",
                "voice",
                "workflow",
            },
            {item.domain for item in registry.registrations()},
        )

        original = handlers.translate
        calls = []

        def replacement(payload, _progress, _cancel_event):
            calls.append(payload)
            return {"replacement": True}

        try:
            handlers.translate = replacement
            result = registry["dubbing.translate"](
                {
                    "session_id": "example",
                    "source_artifact_id": "source",
                },
                lambda *_: None,
                threading.Event(),
            )
        finally:
            handlers.translate = original
        self.assertEqual({"replacement": True}, result)
        self.assertEqual(
            [
                {
                    "session_id": "example",
                    "source_artifact_id": "source",
                }
            ],
            calls,
        )

    def test_job_registry_rejects_duplicate_or_unowned_handlers(self):
        registry = JobHandlerRegistry()

        def handler(_payload, _progress, _cancel_event):
            return {}

        registry.register("example", handler, domain="test")
        with self.assertRaisesRegex(ValueError, "already registered"):
            registry.register("example", handler, domain="other")
        with self.assertRaisesRegex(ValueError, "needs a domain"):
            JobHandlerRegistry().register("example", handler, domain="")
        validated = JobHandlerRegistry()
        validated.register(
            "validated",
            handler,
            domain="test",
            payload_contract=JobPayloadContract(("session_id",)),
        )
        with self.assertRaisesRegex(ValueError, "session_id"):
            validated["validated"]({}, lambda *_: None, threading.Event())

    def test_extracted_voice_registry_handlers_remain_late_bound(self):
        handlers = self.app.extensions["pandrator"]["workflow_handlers"]
        registrations = {
            "voice.transcribe": "transcribe_voice",
            "voice.normalize_recording": "normalize_voice_recording",
            "voice.publish": "publish_voice",
            "voice.unpublish": "unpublish_voice",
            "rvc.model.upload": "upload_rvc_model",
            "rvc.convert": "convert_with_rvc",
        }
        payload = {
            key: "test"
            for key in (
                "voice_id",
                "sample_artifact_id",
                "source_artifact_id",
                "service_id",
                "pth_artifact_id",
                "index_artifact_id",
            )
        }
        progress, cancel = lambda *_args: None, threading.Event()
        for kind, name in registrations.items():
            with self.subTest(kind=kind), patch.object(handlers, name) as replacement:
                expected = {"late_bound": kind}
                replacement.return_value = expected
                self.assertIs(expected, handlers.handler_registry[kind](payload, progress, cancel))
                replacement.assert_called_once_with(payload, progress, cancel)

    def test_extracted_source_registry_handlers_remain_late_bound(self):
        handlers = self.app.extensions["pandrator"]["workflow_handlers"]
        registrations = {
            "source.download_url": "download_source_url",
            "source.reuse": "reuse_source",
            "source.clean": "clean_source",
            "text.prepare": "prepare_text",
            "source.cleaning_dispatch.prepare": "prepare_source_cleaning_dispatch",
        }
        payload = {
            key: "test"
            for key in (
                "session_id",
                "url",
                "artifact_id",
                "source_artifact_id",
                "source_cleaning_dispatch_run_id",
            )
        }
        progress, cancel = lambda *_args: None, threading.Event()
        for kind, name in registrations.items():
            with self.subTest(kind=kind), patch.object(handlers, name) as replacement:
                expected = {"late_bound": kind}
                replacement.return_value = expected
                self.assertIs(expected, handlers.handler_registry[kind](payload, progress, cancel))
                replacement.assert_called_once_with(payload, progress, cancel)

    def test_generation_plan_store_captures_fresh_dependencies_and_forwards_identity(self):
        from pandrator.web.workflow import workflow_handlers

        handlers = self.app.extensions["pandrator"]["workflow_handlers"]
        records, settings, caller_session = [{"text": "Narration."}], {"voice": "fixture"}, object()
        fields = {"database": object()}
        fields.update(
            {
                name: lambda *_args, **_kwargs: None
                for name in (
                    "_is_subtitle_generation_record",
                    "_usable_language",
                    "_optimization_text_hash",
                )
            }
        )
        helpers = {
            name: lambda *_args, **_kwargs: None
            for name in (
                "_generation_segmentation_settings",
                "_secret_free_tts_settings",
                "_default_silence_after_ms",
            )
        }
        with (
            patch.multiple(handlers, **fields),
            patch.multiple(workflow_handlers, **helpers),
            patch.object(workflow_handlers, "_store_generation_plan_impl") as owner,
        ):
            expected = ("revision", ["segment"])
            owner.return_value = expected
            result = handlers._store_generation_plan(
                "session",
                records,
                settings=settings,
                source_revision_id="source-revision",
                source_artifact_id="source-artifact",
                db_session=caller_session,
                force_new=True,
            )
            self.assertIs(expected, result)
            owner.assert_called_once()
            context, session_id, sent_records = owner.call_args.args
            self.assertEqual("session", session_id)
            self.assertIs(records, sent_records)
            self.assertIs(settings, owner.call_args.kwargs["settings"])
            self.assertIs(caller_session, owner.call_args.kwargs["db_session"])
            self.assertEqual(
                {
                    "settings": settings,
                    "source_revision_id": "source-revision",
                    "source_artifact_id": "source-artifact",
                    "db_session": caller_session,
                    "force_new": True,
                    "prepared_rows": None,
                },
                owner.call_args.kwargs,
            )
            for name, value in {**fields, **helpers}.items():
                self.assertIs(value, getattr(context, name))
            replacements = {name: object() for name in fields}
            later_helpers = {name: object() for name in helpers}
            with (
                patch.multiple(handlers, **replacements),
                patch.multiple(workflow_handlers, **later_helpers),
            ):
                handlers._store_generation_plan("session", records, settings=settings)
            latest = owner.call_args.args[0]
            self.assertIsNot(context, latest)
            for name, value in {**replacements, **later_helpers}.items():
                self.assertIs(value, getattr(latest, name))
            self.assertEqual(
                {
                    "settings": settings,
                    "source_revision_id": None,
                    "source_artifact_id": None,
                    "db_session": None,
                    "force_new": False,
                    "prepared_rows": None,
                },
                owner.call_args.kwargs,
            )

    def test_tts_registry_exposes_and_dispatches_the_provider_protocol(self):
        class RecordingAdapter:
            service_id = "xtts"

            def __init__(self):
                self.calls = []

            def capabilities(self, service):
                return TtsCapabilities(dynamic_catalog=True)

            def health(self, service):
                return TtsHealth(True, True)

            def enrich_catalog(self, service, *, api_key=""):
                return {"models": ["recorded"]}

            def synthesize(self, text, settings, **options):
                self.calls.append((text, settings, options))
                return "audio"

            def upload_voice(
                self,
                wav_file_path,
                *,
                base_url,
                service,
                prompt_text=None,
                mode=None,
                voice_id=None,
                api_key="",
            ):
                return "voice-id"

            def delete_voice(
                self,
                voice_id,
                *,
                base_url,
                service,
                api_key="",
            ):
                return True

        registry = TtsProviderRegistry()
        adapter = RecordingAdapter()
        self.assertIsInstance(adapter, TtsProviderAdapter)
        registry.replace(adapter)
        result = registry.synthesize(
            "Hello",
            {"service": "XTTS"},
            max_attempts=2,
        )
        self.assertEqual("audio", result)
        self.assertEqual("Hello", adapter.calls[0][0])
        self.assertEqual(2, adapter.calls[0][2]["max_attempts"])
        policy = TtsRetryPolicy.from_settings({"max_attempts": 100, "retry_max_delay_seconds": 0})
        self.assertEqual(20, policy.max_attempts)
        self.assertEqual(90.0, policy.maximum_delay_seconds)

        def invalid_synthesis(_text, _settings, **_options):
            raise ValueError("invalid voice")

        adapter.synthesize = invalid_synthesis
        with self.assertRaises(TtsProviderConfigurationError) as raised:
            registry.synthesize("Hello", {"service": "XTTS"})
        self.assertFalse(raised.exception.retryable)

    def test_audio_cpp_adapter_is_selected_and_reuses_one_session(self):
        registry = TtsProviderRegistry()
        base_settings = {
            "service": "Custom",
            "openai_audio_endpoint": "audio-cpp-experimental",
            "model": "fish-audio-s2-pro",
            "provider_configs": [
                {
                    "id": "audio-cpp-experimental",
                    "name": "audio.cpp",
                    "provider": "openai",
                    "api_base": "http://127.0.0.1:8080",
                    "adapter": "audio_cpp",
                    "speech_path": "/v1/audio/speech",
                }
            ],
        }

        self.assertEqual("audio_cpp", registry.service_id_for_settings(base_settings))
        self.assertEqual(
            "xtts",
            registry.service_id_for_settings({**base_settings, "preview_service_id": "xtts"}),
        )
        capabilities = registry.synthesis_capabilities(base_settings)
        self.assertFalse(capabilities.batch_synthesis)
        self.assertFalse(capabilities.streaming_batch)
        with patch(
            "pandrator.logic.tts_handler.text_to_audio",
            side_effect=["one", "two"],
        ) as synthesize:
            registry.synthesize("First", dict(base_settings))
            registry.synthesize("Second", dict(base_settings))

        first_session = synthesize.call_args_list[0].kwargs["request_session"]
        second_session = synthesize.call_args_list[1].kwargs["request_session"]
        self.assertIs(first_session, second_session)

        with patch(
            "pandrator.logic.tts_handler.text_to_audio",
            side_effect=["three", "four"],
        ) as synthesize_again:
            registry.synthesize("Third", dict(base_settings))
            registry.synthesize("Fourth", dict(base_settings))
        self.assertIs(
            first_session,
            synthesize_again.call_args_list[0].kwargs["request_session"],
        )
        self.assertIs(
            first_session,
            synthesize_again.call_args_list[1].kwargs["request_session"],
        )

        with patch(
            "pandrator.logic.tts_handler.text_to_audio",
            return_value=None,
        ):
            failed = registry.synthesize("No audio", dict(base_settings))
        self.assertIsNone(failed)

    def test_audio_cpp_preserves_failure_details_and_retryability(self):
        registry = TtsProviderRegistry()
        settings = {"service": "audio.cpp", "model": "voxcpm2_q8_0"}
        for retryable in (False, True):
            with self.subTest(retryable=retryable):
                failure = tts_handler.TtsGenerationError(
                    "Speech generation failed (audio.cpp / voxcpm2_q8_0, HTTP 500): explanation",
                    retryable=retryable,
                )
                with patch("pandrator.logic.tts_handler.text_to_audio", side_effect=failure):
                    with self.assertRaises(TtsProviderError) as caught:
                        registry.synthesize("Test.", settings)
                self.assertEqual(str(failure), str(caught.exception))
                self.assertEqual(retryable, caught.exception.retryable)

    def test_audio_cpp_catalogue_uses_configured_models_and_model_voices(self):
        registry = TtsProviderRegistry()
        service = {
            "id": "audio-cpp-experimental",
            "adapter": "audio_cpp",
            "api_base": "http://127.0.0.1:8088",
            "models_path": "/v1/models",
            "voices_path": "/v1/audio/voices",
            "default_model": "fish",
            "default_voice": "sofia",
            "voices": ["manual"],
            "voice_catalogues": {"fish": ["cached-fish-reference"]},
            "default_voices": {"fish": "cached-fish-reference"},
        }
        with (
            patch(
                "pandrator.logic.tts_handler.get_audio_cpp_model_catalog",
                return_value=[
                    {"id": "fish", "family": "fish_audio", "task": "tts"},
                    {"id": "breeze", "family": "breeze_tts", "task": "clon"},
                    {"id": "omnivoice", "family": "omnivoice", "task": "clon"},
                ],
            ),
            patch(
                "pandrator.logic.tts_handler.get_audio_cpp_voice_catalog",
                side_effect=[
                    ["narrator"],
                    ["breeze-voice"],
                    ["narrator", "reader"],
                ],
            ),
        ):
            catalogue = registry.enrich_catalog(service)

        self.assertEqual(["fish", "breeze", "omnivoice"], catalogue["models"])
        self.assertEqual(
            {
                "fish": ["cached-fish-reference", "narrator"],
                "breeze": ["breeze-voice"],
                "omnivoice": ["narrator", "reader"],
            },
            catalogue["voice_catalogues"],
        )
        self.assertEqual(
            ["cached-fish-reference", "narrator", "breeze-voice", "reader"],
            catalogue["voices"],
        )
        self.assertEqual("cached-fish-reference", catalogue["default_voice"])
        self.assertEqual("optional_cloning", catalogue["model_voice_modes"]["breeze"])
        self.assertEqual("fish", catalogue["default_model"])

    def test_audio_cpp_live_catalogue_excludes_models_not_configured_in_server(self):
        registry = TtsProviderRegistry()
        service = {
            "id": "audio_cpp",
            "adapter": "audio_cpp",
            "api_base": "http://127.0.0.1:8080",
            "default_model": "not-installed",
            "model_catalog": [
                {"id": "installed", "family": "fish_audio"},
                {"id": "not-installed", "family": "qwen3_tts"},
            ],
        }
        with (
            patch(
                "pandrator.logic.tts_handler.get_audio_cpp_model_catalog",
                return_value=[{"id": "installed", "task": "tts"}],
            ),
            patch(
                "pandrator.logic.tts_handler.get_audio_cpp_voice_catalog",
                return_value=[],
            ),
        ):
            catalogue = registry.enrich_catalog(service)

        self.assertEqual(["installed"], catalogue["models"])
        self.assertEqual("installed", catalogue["default_model"])

    def test_audio_cpp_live_qwen_catalogue_keeps_static_segment_recommendation(self):
        registry = TtsProviderRegistry()
        service = {
            "id": "audio_cpp",
            "adapter": "audio_cpp",
            "api_base": "http://127.0.0.1:8060",
            "model_catalog": [{"id": "qwen3_tts_1_7b_base_q8_0"}],
        }
        with (
            patch(
                "pandrator.logic.tts_handler.get_audio_cpp_model_catalog",
                return_value=[
                    {
                        "id": "qwen3_tts_1_7b_base_q8_0",
                        "task": "tts",
                    }
                ],
            ),
            patch(
                "pandrator.logic.tts_handler.get_audio_cpp_voice_catalog",
                return_value=[],
            ),
        ):
            catalogue = registry.enrich_catalog(service)

        self.assertEqual(
            350,
            catalogue["model_catalog"][0]["recommended_chunk_characters"],
        )

    def test_audio_cpp_static_catalogue_refreshes_metadata_without_network(self):
        catalogue = _audio_cpp_static_model_catalog(
            {
                "models": ["qwen3_tts_1_7b_base_q8_0"],
                "model_catalog": [{"id": "qwen3_tts_1_7b_base_q8_0"}],
            }
        )

        self.assertEqual(350, catalogue[0]["recommended_chunk_characters"])


if __name__ == "__main__":
    unittest.main()
