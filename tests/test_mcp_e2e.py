import asyncio
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest import mock

from pydantic import ValidationError

from pandrator_mcp.context import McpRuntime
from pandrator_mcp.errors import PandratorMcpError
from pandrator_mcp.network_policy import TargetMode
from pandrator_mcp.schemas import (
    BrowseLocalSourcesInput,
    ConfigureTtsInput,
    CreateTextSourceInput,
    DownloadArtifactInput,
    ImportLocalSourceInput,
    ListGenerationRunsInput,
    PlanWorkflowInput,
    TtsCatalogInput,
    TtsCatalogRefreshInput,
)
from pandrator_mcp.targets import LocalSourceRoot, TargetProfile
from pandrator_mcp.tools.e2e import (
    _open_contained_file,
    _safe_tts_service,
    _voice_is_valid_for_model,
    browse_local_sources,
    configure_tts,
    create_text_source,
    download_artifact,
    import_local_source,
    list_generation_runs,
    refresh_tts_catalog,
    tts_catalog,
)
from pandrator_mcp.tools.workflow import plan_workflow


def test_audio_cpp_model_selectability_preserves_unknown_health_and_advertisement():
    for availability, expected, reason in (
        (None, None, "health_unknown"),
        (False, False, "service_unavailable"),
        (True, True, "available"),
    ):
        service = {
            "id": "audio_cpp",
            "adapter": "audio_cpp",
            "available": availability,
            "models": ["listed-model"],
            "model_catalog": [{"id": "listed-model"}, {"id": "other-model"}],
        }
        rows = _safe_tts_service(service, detail="summary")["model_states"]
        assert rows[0] == {
            "id": "listed-model",
            "listed": True,
            "selectable": expected,
            "selectability_reason": reason,
            "loaded": None,
        }
        assert rows[1] == {
            "id": "other-model",
            "listed": False,
            "selectable": False,
            "selectability_reason": "not_advertised",
            "loaded": None,
        }


class _Application:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.uploaded = b""

    def list_sources(self):
        return {"items": []}

    def initialize_upload(self, **kwargs):
        self.calls.append(("initialize_upload", kwargs))
        return {
            "id": "upload-1",
            "state": "open",
            "chunk_size": 1024 * 1024,
            "chunk_count": 1,
            "received": [],
        }

    def upload_chunk(self, upload_id, index, body, *, sha256):
        self.calls.append(
            (
                "upload_chunk",
                {
                    "upload_id": upload_id,
                    "index": index,
                    "sha256": sha256,
                },
            )
        )
        self.uploaded += body
        return {"index": index}

    def complete_upload(self, upload_id, *, size_bytes=0):
        self.calls.append(("complete_upload", {"upload_id": upload_id, "size_bytes": size_bytes}))
        return {
            "artifact_id": "artifact-1",
            "source_asset_id": "source-1",
        }

    def attach_existing_source(self, session_id, **kwargs):
        self.calls.append(("attach", {"session_id": session_id, **kwargs}))
        return {"id": "attachment-1", "session_revision": 2}

    def tts_catalog(
        self,
        *,
        refresh=False,
        service_id=None,
        workspace_id=None,
        session_id=None,
        model=None,
        view=None,
    ):
        arguments = {"refresh": refresh, "service_id": service_id}
        for key, value in (
            ("workspace_id", workspace_id),
            ("session_id", session_id),
            ("model", model),
            ("view", view),
        ):
            if value is not None:
                arguments[key] = value
        self.calls.append(("tts_catalog", arguments))
        return {
            "default_service": "service-a",
            "revision": 7,
            "services": getattr(
                self,
                "services",
                [
                    {
                        "id": "service-a",
                        "name": "Service A",
                        "available": True,
                        "models": ["model-a"],
                        "default_model": "model-a",
                        "voices": ["native-a"],
                        "default_voice": "native-a",
                        "generation_prompt_models": ["model-a"],
                        "base_url": "https://must-not-leak.example",
                        "credential_reference": "must-not-leak",
                    }
                ],
            ),
        }

    def refresh_tts_catalog(self, *, workspace_id=None, service_id=None):
        arguments = {
            key: value
            for key, value in (
                ("workspace_id", workspace_id),
                ("service_id", service_id),
            )
            if value is not None
        }
        self.calls.append(("refresh_tts_catalog", arguments))
        if hasattr(self, "refreshed_services"):
            self.services = self.refreshed_services
        return {
            "default_service": "service-a",
            "revision": 8,
            "services": getattr(self, "services", []),
        }

    def list_voices(self, *, workspace_id=None, session_id=None):
        arguments = {
            key: value
            for key, value in (("workspace_id", workspace_id), ("session_id", session_id))
            if value is not None
        }
        self.calls.append(("list_voices", arguments))
        return {
            "items": getattr(
                self,
                "voices",
                [
                    {
                        "id": "managed-1",
                        "name": "Narrator",
                        "language": "en",
                        "revision": 3,
                        "metadata_json": {
                            "providers": {
                                "service-a": {
                                    "status": "ready",
                                    "voice_id": "provider-voice-9",
                                    "credential": "must-not-leak",
                                }
                            }
                        },
                    }
                ],
            )
        }

    def get_session_settings(self, session_id, section):
        self.calls.append(("get_session_settings", {"session_id": session_id, "section": section}))
        return {"revision": 4, "override": getattr(self, "settings_override", {"speed": 0.95})}

    def update_session_settings(self, session_id, **kwargs):
        self.calls.append(("update_session_settings", {"session_id": session_id, **kwargs}))
        value = kwargs.get("value") or {}
        return {
            "revision": 5,
            # The backend's post-change read, which the receipt passes through.
            "tts_route": {
                "service": value.get("service"),
                "model": value.get("model"),
                "voice": value.get("voice"),
                "language": value.get("language"),
                "origin": {
                    key: "session_override" for key in ("service", "model", "voice", "language")
                },
                "language_support": "unverified",
                "language_support_language": "ja",
            },
        }

    def list_generation_runs(self, session_id, **kwargs):
        return {
            "items": [
                {
                    "id": "run-1",
                    "status": "completed",
                    "take_count": 4,
                    "settings_snapshot": {"tts": {"provider_configs": [{"id": "unused"}]}},
                }
            ]
        }

    def get_workflow(self, session_id, *, summary=False):
        return {"stages": []}

    def create_workflow_plan(self, session_id, **kwargs):
        self.calls.append(("create_workflow_plan", {"session_id": session_id, **kwargs}))
        return {"id": "plan-1", **kwargs}

    def artifact_context(self, artifact_id):
        return {
            "artifact": {
                "id": artifact_id,
                "state": "current",
                "size_bytes": 4,
                "content_hash": "a" * 64,
                "relative_path": "artifacts/final.mp4",
                "metadata_json": {},
            }
        }

    def download_artifact(self, artifact_id, destination, **kwargs):
        self.calls.append(
            (
                "download_artifact",
                {"artifact_id": artifact_id, "destination": destination, **kwargs},
            )
        )
        destination.write_bytes(b"data")
        return {
            "path": str(destination),
            "size_bytes": 4,
            "sha256": "a" * 64,
            "resumed": False,
            "reused": False,
        }


def _runtime(root: Path, output: Path | None = None):
    application = _Application()
    profile = TargetProfile(
        name="local",
        mode=TargetMode.LOCAL_MANAGED,
        workspace=str(root),
        local_source_roots=(LocalSourceRoot(name="downloads", path=str(root)),),
        local_output_root=str(output) if output else None,
    )
    return (
        SimpleNamespace(
            profile=profile,
            current_profile=lambda: profile,
            require_application=lambda: application,
        ),
        application,
    )


def _audio_cpp_service(
    models: list[str],
    *,
    available: bool = True,
    default_model: str | None = None,
    **metadata,
) -> dict:
    return {
        "id": "audio_cpp",
        "adapter": "audio_cpp",
        "available": available,
        "models": models,
        "default_model": default_model or (models[0] if models else ""),
        "voices": [],
        "default_voice": "",
        **metadata,
    }


def _tts_catalog_payload(*services: dict) -> dict:
    return {
        "default_service": "audio_cpp",
        "revision": 7,
        "services": list(services),
    }


def _configure_audio_cpp(
    runtime,
    *,
    model=None,
    voice=None,
    key="audio-cpp-test",
    service_id="audio_cpp",
):
    return configure_tts(
        runtime,
        ConfigureTtsInput(
            session_id="session-1",
            service_id=service_id,
            model=model,
            voice=voice,
            expected_revision=4,
            idempotency_key=key,
        ),
    )


class McpEndToEndToolTests(unittest.TestCase):
    def test_export_selector_omission_preserves_defaults_and_explicit_choice(self):
        with tempfile.TemporaryDirectory() as temporary:
            runtime, _application = _runtime(Path(temporary))
            for selection in (None, "auto", "source", "translation", "dual"):
                with self.subTest(selection=selection):
                    arguments = {"session_id": "session-1", "target_stage": "export"}
                    if selection is not None:
                        arguments["subtitle_selection"] = selection
                    plan = plan_workflow(runtime, PlanWorkflowInput(**arguments)).result
                    output = plan["overrides"].get("output", {})
                    if selection is None:
                        self.assertNotIn("subtitle_selection", output)
                    else:
                        self.assertEqual(selection, output["subtitle_selection"])

    def test_configure_tts_receipt_carries_the_backend_route_and_origins(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime, application = _runtime(Path(directory))
            application.services = [
                {
                    "id": "gemini",
                    "adapter": "gemini",
                    "available": True,
                    "models": ["gemini-tts"],
                    "default_model": "gemini-tts",
                    "voices": ["Aoede"],
                    "default_voice": "Aoede",
                }
            ]
            outcome = configure_tts(
                runtime,
                ConfigureTtsInput(
                    session_id="session-1",
                    service_id="gemini",
                    model="gemini-tts",
                    voice="Aoede",
                    language="ja",
                    expected_revision=4,
                    idempotency_key="configure-route-1",
                ),
            )
            route = outcome.result["tts_route"]
            self.assertEqual("gemini", route["service"])
            self.assertEqual("gemini-tts", route["model"])
            self.assertEqual("Aoede", route["voice"])
            self.assertEqual("ja", route["language"])
            self.assertEqual(
                {
                    "service": "session_override",
                    "model": "session_override",
                    "voice": "session_override",
                    "language": "session_override",
                },
                route["origin"],
            )
            self.assertEqual("unverified", route["language_support"])
            self.assertEqual("ja", route["language_support_language"])

    def test_configure_tts_registered_schema_and_mcp_transport(self):
        from mcp import Client

        from pandrator_mcp.server import build_server

        async def exercise():
            with tempfile.TemporaryDirectory() as directory:
                runtime, application = _runtime(Path(directory))
                application.services = [
                    {
                        "id": "gemini",
                        "adapter": "gemini",
                        "available": True,
                        "models": ["gemini-tts"],
                        "default_model": "gemini-tts",
                        "voices": ["Aoede"],
                        "default_voice": "Aoede",
                        "expressive_capabilities": {
                            "gemini-tts": {
                                "instructions": "prompt",
                                "semantic_context": "prompt",
                                "event_tags": {"laugh": "laugh"},
                            }
                        },
                    }
                ]
                async with Client(
                    build_server(runtime), mode="auto", raise_exceptions=True
                ) as client:
                    tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                    schema = tools["pandrator_configure_tts"].input_schema
                    for field in (
                        "tts_context_mode",
                        "performance_context_before",
                        "performance_context_after",
                        "performance_context_max_chars",
                        "performance_allow_vocalizations",
                        "elevenlabs_voice_settings",
                    ):
                        self.assertIn(field, schema["properties"])
                    result = await client.call_tool(
                        "pandrator_configure_tts",
                        {
                            "session_id": "session-1",
                            "service_id": "gemini",
                            "expected_revision": 4,
                            "idempotency_key": "mcp-gemini-1",
                            "tts_context_mode": "both",
                            "performance_context_before": 4,
                            "performance_context_after": 3,
                            "performance_context_max_chars": 6000,
                            "performance_allow_vocalizations": True,
                            "style_instructions": "Clear narration",
                        },
                    )
                    self.assertFalse(result.is_error)
                    value = application.calls[-1][1]["value"]
                    self.assertEqual("both", value["tts_context_mode"])
                    self.assertEqual("gemini-tts", value["xtts_model"])
                    self.assertEqual("Aoede", value["speaker"])
                    updates = len(
                        [name for name, _ in application.calls if name == "update_session_settings"]
                    )
                    bad = await client.call_tool(
                        "pandrator_configure_tts",
                        {
                            "session_id": "session-1",
                            "service_id": "gemini",
                            "expected_revision": 4,
                            "idempotency_key": "mcp-gemini-2",
                            "performance_context_before": 21,
                        },
                    )
                    self.assertTrue(bad.is_error)
                    self.assertEqual(
                        updates,
                        len(
                            [
                                name
                                for name, _ in application.calls
                                if name == "update_session_settings"
                            ]
                        ),
                    )

        asyncio.run(exercise())

    def test_configure_audio_cpp_uses_explicitly_refreshed_advertisement_and_normalizes_aliases(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            runtime, application = _runtime(Path(directory))
            stale = _audio_cpp_service(
                ["qwen3_tts_0_6b_base_q8_0"],
                model_voice_modes={"qwen3_tts_0_6b_base_q8_0": "cloning"},
            )
            refreshed = _audio_cpp_service(
                ["kokoro_82m_q8_0"],
                adapter="audio-cpp",
                voice_catalogues={"kokoro_82m_q8_0": ["af_heart"]},
                model_voice_modes={"kokoro_82m_q8_0": "prebuilt"},
                default_voice="af_heart",
            )
            application.services = [stale]
            application.refreshed_services = [refreshed]
            refreshed_catalog = refresh_tts_catalog(
                runtime, TtsCatalogRefreshInput(service_id="audio_cpp")
            )
            self.assertEqual("kokoro_82m_q8_0", refreshed_catalog["services"][0]["default_model"])

            outcome = _configure_audio_cpp(
                runtime,
                model="KOKORO_82M_Q8_0",
                voice="AF_HEART",
                service_id="AUDIO-CPP",
            )

            self.assertEqual(
                [
                    ("refresh_tts_catalog", {"service_id": "audio_cpp"}),
                    (
                        "tts_catalog",
                        {
                            "refresh": False,
                            "service_id": "audio_cpp",
                            "session_id": "session-1",
                            "model": "KOKORO_82M_Q8_0",
                            "view": "full",
                        },
                    ),
                ],
                [
                    call
                    for call in application.calls
                    if call[0] in {"refresh_tts_catalog", "tts_catalog"}
                ],
            )
            updates = [
                kwargs for name, kwargs in application.calls if name == "update_session_settings"
            ]
            self.assertEqual(1, len(updates))
            self.assertEqual("kokoro_82m_q8_0", updates[0]["value"]["model"])
            self.assertEqual("af_heart", updates[0]["value"]["voice"])
            self.assertEqual("kokoro_82m_q8_0", outcome.result["selection"]["model"])

    def test_configure_audio_cpp_rejects_unadvertised_models_without_refreshing(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime, application = _runtime(Path(directory))
            stale = _audio_cpp_service(["qwen3_tts_0_6b_base_q8_0"])
            application.services = [stale]

            with self.assertRaises(PandratorMcpError) as captured:
                _configure_audio_cpp(runtime, model="not-installed")

            self.assertEqual("validation_error", captured.exception.code)
            self.assertEqual(
                {
                    "refresh": False,
                    "service_id": "audio_cpp",
                    "session_id": "session-1",
                    "model": "not-installed",
                    "view": "full",
                },
                next(values for name, values in application.calls if name == "tts_catalog"),
            )
            self.assertFalse(any(name == "refresh_tts_catalog" for name, _ in application.calls))
            self.assertFalse(
                any(name == "update_session_settings" for name, _ in application.calls)
            )

    def test_configure_audio_cpp_normalizes_case_and_never_refreshes_implicitly(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime, application = _runtime(Path(directory))
            service = _audio_cpp_service(
                ["kokoro_82m_q8_0"],
                model_voice_modes={"kokoro_82m_q8_0": "prebuilt"},
                default_voice="af_heart",
            )
            application.services = [service]

            explicit = _configure_audio_cpp(runtime, model="KOKORO_82M_Q8_0")
            self.assertEqual("kokoro_82m_q8_0", explicit.result["selection"]["model"])
            self.assertEqual(
                {
                    "refresh": False,
                    "service_id": "audio_cpp",
                    "session_id": "session-1",
                    "model": "KOKORO_82M_Q8_0",
                    "view": "full",
                },
                next(values for name, values in application.calls if name == "tts_catalog"),
            )

            application.calls.clear()
            default = _configure_audio_cpp(runtime)
            self.assertEqual("kokoro_82m_q8_0", default.result["selection"]["model"])
            self.assertEqual(
                [
                    {
                        "refresh": False,
                        "service_id": "audio_cpp",
                        "session_id": "session-1",
                        "view": "compact",
                    },
                    {
                        "refresh": False,
                        "service_id": "audio_cpp",
                        "session_id": "session-1",
                        "model": "kokoro_82m_q8_0",
                        "view": "full",
                    },
                ],
                [values for name, values in application.calls if name == "tts_catalog"],
            )
            self.assertFalse(any(name == "refresh_tts_catalog" for name, _ in application.calls))
            self.assertEqual(
                1,
                len([name for name, _ in application.calls if name == "update_session_settings"]),
            )

            default_only = _audio_cpp_service(
                [],
                default_model="kokoro_82m_q8_0",
                default_voice="af_heart",
            )
            application.calls.clear()
            application.services = [default_only]
            explicit_default = _configure_audio_cpp(
                runtime,
                model="KOKORO_82M_Q8_0",
            )
            self.assertEqual("KOKORO_82M_Q8_0", explicit_default.result["selection"]["model"])
            self.assertEqual(
                {
                    "refresh": False,
                    "service_id": "audio_cpp",
                    "session_id": "session-1",
                    "model": "KOKORO_82M_Q8_0",
                    "view": "full",
                },
                next(values for name, values in application.calls if name == "tts_catalog"),
            )
            self.assertFalse(any(name == "refresh_tts_catalog" for name, _ in application.calls))

    def test_configure_tts_does_not_refresh_missing_models_for_other_families(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime, application = _runtime(Path(directory))
            service = {
                "id": "service-a",
                "adapter": "gemini",
                "available": True,
                "models": ["model-a"],
                "default_model": "model-a",
            }
            application.tts_catalog = mock.Mock(return_value=_tts_catalog_payload(service))

            with self.assertRaises(PandratorMcpError) as captured:
                configure_tts(
                    runtime,
                    ConfigureTtsInput(
                        session_id="session-1",
                        service_id="service-a",
                        model="missing-model",
                        expected_revision=4,
                        idempotency_key="non-audio-cpp",
                    ),
                )

            self.assertEqual("validation_error", captured.exception.code)
            application.tts_catalog.assert_called_once_with(
                service_id="service_a",
                session_id="session-1",
                model="missing-model",
                view="full",
            )
            self.assertFalse(any(name == "refresh_tts_catalog" for name, _ in application.calls))
            self.assertFalse(
                any(name == "update_session_settings" for name, _ in application.calls)
            )

    def test_configure_audio_cpp_uses_managed_voice_metadata_after_explicit_refresh(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime, application = _runtime(Path(directory))
            stale = _audio_cpp_service(
                ["qwen3_tts_0_6b_base_q8_0"],
                model_voice_modes={"qwen3_tts_0_6b_base_q8_0": "cloning"},
            )
            refreshed = _audio_cpp_service(
                ["qwen3_tts_1_7b_base_q8_0"],
                model_voice_modes={"qwen3_tts_1_7b_base_q8_0": "cloning"},
            )
            application.services = [stale]
            application.refreshed_services = [refreshed]
            application.voices = [
                {
                    "id": "managed-qwen",
                    "name": "Narrator",
                    "metadata_json": {
                        "providers": {
                            "audio_cpp": {
                                "status": "ready",
                                "voice_id": "fresh-reference",
                            }
                        }
                    },
                }
            ]
            refresh_tts_catalog(runtime, TtsCatalogRefreshInput(service_id="audio_cpp"))

            outcome = _configure_audio_cpp(
                runtime,
                model="qwen3_tts_1_7b_base_q8_0",
                voice="Narrator",
            )

            self.assertEqual("fresh-reference", outcome.result["selection"]["voice"])
            self.assertEqual(
                [
                    ("refresh_tts_catalog", {"service_id": "audio_cpp"}),
                    (
                        "tts_catalog",
                        {
                            "refresh": False,
                            "service_id": "audio_cpp",
                            "session_id": "session-1",
                            "model": "qwen3_tts_1_7b_base_q8_0",
                            "view": "full",
                        },
                    ),
                    ("list_voices", {"session_id": "session-1"}),
                ],
                [
                    call
                    for call in application.calls
                    if call[0] in {"refresh_tts_catalog", "tts_catalog", "list_voices"}
                ],
            )
            self.assertEqual(
                1,
                len([name for name, _ in application.calls if name == "update_session_settings"]),
            )

    def test_configure_audio_cpp_keeps_missing_and_offline_errors_without_refreshing(self):
        cases = (
            ((), "not_found"),
            (
                (
                    _audio_cpp_service(
                        ["kokoro_82m_q8_0"],
                        available=False,
                        availability_reason="audio.cpp is offline",
                    ),
                ),
                "source_unavailable",
            ),
        )
        for services, expected_code in cases:
            with self.subTest(expected_code=expected_code):
                with tempfile.TemporaryDirectory() as directory:
                    runtime, application = _runtime(Path(directory))
                    application.services = list(services)

                    with self.assertRaises(PandratorMcpError) as captured:
                        _configure_audio_cpp(runtime, model="kokoro_82m_q8_0")

                    self.assertEqual(expected_code, captured.exception.code)
                    self.assertEqual(
                        {
                            "refresh": False,
                            "service_id": "audio_cpp",
                            "session_id": "session-1",
                            "model": "kokoro_82m_q8_0",
                            "view": "full",
                        },
                        next(values for name, values in application.calls if name == "tts_catalog"),
                    )
                    self.assertFalse(
                        any(name == "refresh_tts_catalog" for name, _ in application.calls)
                    )
                    self.assertFalse(
                        any(name == "update_session_settings" for name, _ in application.calls)
                    )

    def test_tts_capability_guards_and_atomic_context_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime, application = _runtime(Path(directory))
            application.services = [
                {
                    "id": "gemini",
                    "adapter": "gemini",
                    "available": True,
                    "models": ["gemini-2.5-flash-preview-tts"],
                    "default_model": "gemini-2.5-flash-preview-tts",
                    "voices": ["Aoede"],
                    "default_voice": "Aoede",
                    "expressive_capabilities": {
                        "gemini-2.5-flash-preview-tts": {
                            "instructions": "prompt",
                            "semantic_context": "prompt",
                            "event_tags": {"laugh": "laugh"},
                        }
                    },
                }
            ]
            application.settings_override = {
                "speed": 0.95,
                "service": "audio_cpp",
                "tts_service": "audio_cpp",
                "model": "old",
                "xtts_model": "old",
                "voice": "old",
                "speaker": "old",
            }
            outcome = configure_tts(
                runtime,
                ConfigureTtsInput(
                    session_id="session-1",
                    service_id="gemini",
                    model="gemini-2.5-flash-preview-tts",
                    voice="Aoede",
                    style_instructions="Warm narrator",
                    tts_context_mode="both",
                    performance_context_before=4,
                    performance_context_after=3,
                    performance_context_max_chars=6000,
                    performance_allow_vocalizations=True,
                    expected_revision=4,
                    idempotency_key="gemini-combined-1",
                ),
            )
            updates = [call for call in application.calls if call[0] == "update_session_settings"]
            self.assertEqual(1, len(updates))
            update = updates[0][1]
            self.assertEqual(4, update["expected_revision"])
            self.assertEqual("gemini-combined-1", update["idempotency_key"])
            self.assertEqual("gemini", update["value"]["service"])
            self.assertEqual("gemini", update["value"]["tts_service"])
            self.assertEqual("gemini-2.5-flash-preview-tts", update["value"]["xtts_model"])
            self.assertEqual("Aoede", update["value"]["speaker"])
            self.assertEqual("both", update["value"]["tts_context_mode"])
            self.assertTrue(update["value"]["performance_allow_vocalizations"])
            self.assertEqual(0.95, update["value"]["speed"])
            self.assertEqual(5, outcome.result["settings_revision"])
            self.assertEqual(6000, outcome.result["selection"]["context"]["max_chars"])

            application.calls.clear()
            application.services[0]["expressive_capabilities"]["gemini-2.5-flash-preview-tts"] = {
                "instructions": "none",
                "semantic_context": "none",
                "event_tags": {},
            }
            for changes in (
                {"tts_context_mode": "before"},
                {"style_instructions": "unsupported"},
                {"performance_allow_vocalizations": True},
            ):
                with self.assertRaises(PandratorMcpError) as captured:
                    configure_tts(
                        runtime,
                        ConfigureTtsInput(
                            session_id="session-1",
                            service_id="gemini",
                            expected_revision=4,
                            idempotency_key="gemini-reject-1",
                            **changes,
                        ),
                    )
                self.assertEqual("validation_error", captured.exception.code)
            self.assertFalse(
                any(name == "update_session_settings" for name, _ in application.calls)
            )

            clear = configure_tts(
                runtime,
                ConfigureTtsInput(
                    session_id="session-1",
                    service_id="gemini",
                    style_instructions="",
                    tts_context_mode="off",
                    performance_allow_vocalizations=False,
                    expected_revision=4,
                    idempotency_key="gemini-clear-1",
                ),
            )
            self.assertEqual("", application.calls[-1][1]["value"]["generation_prompt"])
            self.assertTrue(clear.result["selection"]["style_instructions_applied"])

    def test_tts_provider_aliases_and_native_elevenlabs_voice_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime, application = _runtime(Path(directory))
            application.services = [
                {
                    "id": "elevenlabs",
                    "adapter": "elevenlabs_native",
                    "available": True,
                    "models": ["eleven_v3", "eleven_multilingual_v2"],
                    "default_model": "eleven_v3",
                    "voices": ["new-voice"],
                    "default_voice": "new-voice",
                    "expressive_capabilities": {
                        "eleven_v3": {
                            "instructions": "inline",
                            "semantic_context": "none",
                            "event_tags": {"laugh": "[laughs]"},
                        },
                        "eleven_multilingual_v2": {
                            "instructions": "none",
                            "semantic_context": "field",
                            "event_tags": {},
                        },
                    },
                }
            ]
            application.settings_override = {
                "elevenlabs_model": "old",
                "elevenlabs_voice_id": "old-voice",
                "voice": "old-voice",
                "speaker": "old-voice",
                "keep": 42,
            }
            native_settings = {
                "stability": 0.3,
                "similarity_boost": 0.8,
                "style": 0.2,
                "speed": 1.15,
                "use_speaker_boost": True,
            }
            outcome = configure_tts(
                runtime,
                ConfigureTtsInput(
                    session_id="session-1",
                    service_id="elevenlabs",
                    model="eleven_v3",
                    elevenlabs_voice_settings=native_settings,
                    expected_revision=4,
                    idempotency_key="eleven-v3-1",
                ),
            )
            value = application.calls[-1][1]["value"]
            self.assertNotIn("elevenlabs_model", value)
            self.assertNotIn("elevenlabs_voice_id", value)
            self.assertEqual("new-voice", value["voice"])
            self.assertEqual("new-voice", value["speaker"])
            self.assertEqual("eleven_v3", value["xtts_model"])
            self.assertEqual(native_settings, value["elevenlabs_voice_settings"])
            self.assertEqual(42, value["keep"])
            self.assertEqual(
                native_settings, outcome.result["selection"]["elevenlabs_voice_settings"]
            )
            application.services[0]["voices"] = []
            application.services[0]["default_voice"] = ""
            configure_tts(
                runtime,
                ConfigureTtsInput(
                    session_id="session-1",
                    service_id="elevenlabs",
                    model="eleven_v3",
                    expected_revision=4,
                    idempotency_key="eleven-no-voice-1",
                ),
            )
            self.assertEqual("", application.calls[-1][1]["value"]["voice"])
            self.assertEqual("", application.calls[-1][1]["value"]["speaker"])
            application.calls.clear()
            for bad in (
                {"stability": float("nan")},
                {"speed": True},
                {"speed": 0.69},
                {"speed": 1.21},
                {"style": 1.01},
                {"unknown": 1},
                {"use_speaker_boost": None},
            ):
                with self.assertRaises(ValidationError):
                    ConfigureTtsInput(
                        session_id="session-1",
                        service_id="elevenlabs",
                        elevenlabs_voice_settings=bad,
                        expected_revision=4,
                        idempotency_key="eleven-invalid",
                    )
            self.assertFalse(
                any(name == "update_session_settings" for name, _ in application.calls)
            )
            configure_tts(
                runtime,
                ConfigureTtsInput(
                    session_id="session-1",
                    service_id="elevenlabs",
                    model="eleven_multilingual_v2",
                    elevenlabs_voice_settings={},
                    expected_revision=4,
                    idempotency_key="eleven-clear-1",
                ),
            )
            self.assertEqual({}, application.calls[-1][1]["value"]["elevenlabs_voice_settings"])
            application.services = [
                {
                    "id": "other",
                    "adapter": "openai_compatible",
                    "available": True,
                    "models": ["m"],
                    "default_model": "m",
                }
            ]
            application.calls.clear()
            with self.assertRaises(PandratorMcpError):
                configure_tts(
                    runtime,
                    ConfigureTtsInput(
                        session_id="session-1",
                        service_id="other",
                        elevenlabs_voice_settings={},
                        expected_revision=4,
                        idempotency_key="non-eleven-1",
                    ),
                )
            self.assertFalse(
                any(name == "update_session_settings" for name, _ in application.calls)
            )

    def test_browse_and_import_use_only_approved_relative_regular_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "lesson.srt"
            source.write_bytes(b"one\ntwo\n")
            outside = root.parent / f"{root.name}-outside.txt"
            outside.write_bytes(b"outside")
            link = root / "escape.txt"
            link.symlink_to(outside)
            self.addCleanup(outside.unlink, missing_ok=True)
            runtime, application = _runtime(root)

            listed = browse_local_sources(
                runtime,
                BrowseLocalSourcesInput(root="downloads", sort="name_asc"),
            )
            self.assertEqual(["lesson.srt"], [item["relative_path"] for item in listed["items"]])
            self.assertNotIn(str(root), str(listed))

            imported = import_local_source(
                runtime,
                ImportLocalSourceInput(
                    session_id="session-1",
                    root="downloads",
                    relative_path="lesson.srt",
                    expected_session_revision=1,
                    idempotency_key="import:lesson:1",
                ),
            )
            self.assertEqual(source.read_bytes(), application.uploaded)
            self.assertEqual("source-1", imported.result["source_asset_id"])
            self.assertEqual("attach", application.calls[-1][0])

            with self.assertRaises(PandratorMcpError) as captured:
                import_local_source(
                    runtime,
                    ImportLocalSourceInput(
                        session_id="session-1",
                        root="downloads",
                        relative_path="escape.txt",
                        expected_session_revision=2,
                        idempotency_key="import:escape:1",
                    ),
                )
            self.assertEqual("network_policy_denied", captured.exception.code)

    def test_a_home_folder_shows_no_hidden_files_and_its_newest_recording_first(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve(strict=True)
            keys = root / ".ssh"
            keys.mkdir()
            (keys / "id_test").write_text("not a real key", encoding="utf-8")
            (root / ".settings").write_text("mine", encoding="utf-8")
            old = 1_700_000_000
            for number in range(60):
                folder = root / f"archive {number:02}"
                folder.mkdir()
                for name in range(100):
                    file = folder / f"{name}.txt"
                    file.touch()
                    os.utime(file, (old, old))
                os.utime(folder, (old, old))
            recordings = root / "recordings" / "today"
            recordings.mkdir(parents=True)
            newest = recordings / "talk.wav"
            newest.write_bytes(b"sound")
            os.utime(newest, (old + 9_000_000_000, old + 9_000_000_000))
            runtime, _application = _runtime(root)

            def browse(**arguments):
                return browse_local_sources(
                    runtime, BrowseLocalSourcesInput(root="downloads", **arguments)
                )

            listed = browse(recursive=True, limit=200)
            self.assertEqual("recordings/today/talk.wav", listed["items"][0]["relative_path"])
            near = [item["name"] for item in browse(sort="name_asc", limit=200)["items"]]
            self.assertEqual(61, len(near))
            self.assertFalse([name for name in near if name.startswith(".")])
            self.assertEqual([], browse(recursive=True, query="id_test")["items"])

            with self.assertRaises(PandratorMcpError) as captured:
                browse(directory=".ssh")
            self.assertEqual("network_policy_denied", captured.exception.code)
            for system in ("posix", "nt"):
                for path in (".ssh/id_test", ".settings"):
                    with (
                        self.subTest(system=system, path=path),
                        mock.patch("pandrator_mcp.tools.e2e.os.name", system),
                        self.assertRaises(PandratorMcpError) as captured,
                    ):
                        _open_contained_file(root, tuple(path.split("/")))
                    self.assertEqual("network_policy_denied", captured.exception.code)

            # A person may approve such a folder itself.
            runtime, _application = _runtime(keys)
            self.assertEqual(["id_test"], [item["name"] for item in browse()["items"]])
            os.close(_open_contained_file(keys, ("id_test",)))

    @unittest.skipUnless(os.name == "nt", "Windows marks hidden folders with an attribute.")
    def test_what_windows_hides_is_not_shown_either(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve(strict=True)
            hidden = root / "AppData"
            hidden.mkdir()
            (hidden / "settings.txt").write_text("mine", encoding="utf-8")
            subprocess.run(["attrib", "+h", str(hidden)], check=True)
            runtime, _application = _runtime(root)
            listed = browse_local_sources(
                runtime, BrowseLocalSourcesInput(root="downloads", recursive=True)
            )
            self.assertEqual([], listed["items"])
            with self.assertRaises(PandratorMcpError):
                _open_contained_file(root, ("AppData", "settings.txt"))

    def test_local_import_has_a_windows_safe_open_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve(strict=True)
            source = root / "windows-test.txt"
            source.write_text("hello", encoding="utf-8")

            with mock.patch("pandrator_mcp.tools.e2e.os.name", "nt"):
                descriptor = _open_contained_file(root, ("windows-test.txt",))
            try:
                self.assertEqual(b"hello", os.read(descriptor, 5))
            finally:
                os.close(descriptor)

    def test_create_text_source_uploads_utf8_and_attaches_without_echoing_text(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime, application = _runtime(root)
            text = "Hello from the MCP. Zażółć gęślą jaźń."

            created = create_text_source(
                runtime,
                CreateTextSourceInput(
                    session_id="session-1",
                    text=text,
                    filename="hello.txt",
                    expected_session_revision=1,
                    idempotency_key="text-source:hello:1",
                ),
            )

            self.assertEqual(text.encode("utf-8"), application.uploaded)
            self.assertEqual("source-1", created.result["source_asset_id"])
            self.assertEqual("hello.txt", created.result["filename"])
            self.assertNotIn(text, str(created.result))
            self.assertEqual("attach", application.calls[-1][0])

    def test_catalog_configuration_export_and_delivery_are_typed_and_safe(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "outputs"
            runtime, application = _runtime(root, output)

            with self.assertRaises(ValidationError):
                TtsCatalogInput(refresh=True)

            catalog = tts_catalog(runtime, TtsCatalogInput())
            self.assertEqual("service-a", catalog["services"][0]["id"])
            self.assertNotIn("base_url", catalog["services"][0])
            self.assertNotIn("credential", str(catalog))
            self.assertEqual(1, catalog["services"][0]["voice_count"])
            self.assertNotIn("voices", catalog["services"][0])
            self.assertEqual(1, len(catalog["managed_voices"]))
            filtered = tts_catalog(
                runtime,
                TtsCatalogInput(
                    service_id="SERVICE-A",
                    model="MODEL-A",
                    available_only=True,
                    detail="full",
                ),
            )
            self.assertEqual(["native-a"], filtered["services"][0]["voices"])

            vertex_services = [
                {
                    "id": "google_vertex",
                    "name": "Vertex AI",
                    "adapter": "vertex",
                    "available": True,
                    "models": ["gemini-2.5-pro-preview-tts"],
                    "voices": ["Kore"],
                    "default_model": "gemini-2.5-pro-preview-tts",
                    "default_voice": "Kore",
                }
            ]

            async def verify_registered_catalogue():
                from mcp import Client
                from mcp.types import TextContent

                from pandrator_mcp.server import build_server

                async with Client(
                    build_server(cast(McpRuntime, runtime)), mode="auto", raise_exceptions=True
                ) as client:
                    tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                    schema = tools["pandrator_get_tts_catalog"].input_schema
                    self.assertTrue(schema["properties"]["include_managed_voices"]["default"])
                    with mock.patch.object(
                        application, "list_voices", wraps=application.list_voices
                    ) as list_voices:
                        structured = await client.call_tool(
                            "pandrator_get_tts_catalog",
                            {
                                "service_id": "google_vertex",
                                "model": "gemini-2.5-pro-preview-tts",
                                "include_managed_voices": False,
                                "response_mode": "structured",
                            },
                        )
                        list_voices.assert_not_called()

                result = structured.structured_content["result"]
                self.assertEqual([], result["managed_voices"])
                self.assertEqual(["google_vertex"], [item["id"] for item in result["services"]])
                self.assertEqual(["gemini-2.5-pro-preview-tts"], result["services"][0]["models"])
                self.assertLess(len(json.dumps(result).encode("utf-8")), 4 * 1024)
                content = structured.content[0]
                self.assertIsInstance(content, TextContent)
                assert isinstance(content, TextContent)
                marker = content.text
                self.assertEqual("structuredContent", json.loads(marker)["data"])
                self.assertLess(len(marker), 500)
                self.assertNotIn("gemini-2.5-pro-preview-tts", marker)

            with mock.patch.object(application, "services", vertex_services, create=True):
                asyncio.run(verify_registered_catalogue())

            configured = configure_tts(
                runtime,
                ConfigureTtsInput(
                    session_id="session-1",
                    service_id="SERVICE-A",
                    model="MODEL-A",
                    voice="Narrator",
                    language="de",
                    style_instructions="Warm, clear course narration.",
                    expected_revision=4,
                    idempotency_key="tts:configure:1",
                ),
            )
            self.assertEqual("provider-voice-9", configured.result["selection"]["voice"])
            update = next(
                call for call in application.calls if call[0] == "update_session_settings"
            )
            self.assertEqual(0.95, update[1]["value"]["speed"])
            self.assertEqual(
                "Warm, clear course narration.",
                update[1]["value"]["generation_prompt"],
            )

            runs = list_generation_runs(
                runtime,
                ListGenerationRunsInput(session_id="session-1"),
            )
            self.assertNotIn("settings_snapshot", runs["items"][0])
            plan = plan_workflow(
                runtime,
                PlanWorkflowInput(
                    session_id="session-1",
                    target_stage="export",
                    generation_run_id="run-1",
                    subtitle_mode="burned",
                    subtitle_selection="translation",
                ),
            )
            plan = plan.result
            self.assertEqual("export", plan["target_stage"])
            self.assertFalse(plan["continuation"])
            self.assertEqual("run-1", plan["overrides"]["output"]["generation_run_id"])

            downloaded = download_artifact(
                runtime,
                DownloadArtifactInput(
                    artifact_id="artifact-1",
                    filename="../course-final.mp4",
                ),
            )
            self.assertEqual((output / "course-final.mp4").resolve(), Path(downloaded["path"]))
            self.assertEqual(b"data", Path(downloaded["path"]).read_bytes())

    def test_download_artifact_defaults_to_workspace_exports_for_local_managed(self):
        with tempfile.TemporaryDirectory() as root_dir:
            workspace = Path(root_dir) / "workspace"
            workspace.mkdir()
            application = _Application()
            profile = TargetProfile(
                name="managed-local",
                mode=TargetMode.LOCAL_MANAGED,
                workspace=str(workspace),
                local_output_root=None,
            )
            runtime = SimpleNamespace(
                profile=profile,
                current_profile=lambda: profile,
                require_application=lambda: application,
            )
            downloaded = download_artifact(
                runtime,
                DownloadArtifactInput(
                    artifact_id="artifact-1",
                    filename="output.mp4",
                ),
            )
            expected_path = workspace / "exports" / "output.mp4"
            self.assertEqual(expected_path.resolve(), Path(downloaded["path"]))
            self.assertEqual(b"data", expected_path.read_bytes())


if __name__ == "__main__":
    unittest.main()


def test_configuration_filters_heavy_model_detail_and_preserves_advertised_models():
    from types import SimpleNamespace

    application = mock.Mock()
    application.tts_catalog.return_value = _tts_catalog_payload(
        {
            "id": "audio_cpp",
            "models": ["model-a", "model-b"],
            "model_catalog": [{"id": "model-a"}, {"id": "model-b"}],
            "voice_catalogues": {"model-a": ["voice-a"], "model-b": ["voice-b"]},
            "voice_metadata": {
                "model-a:voice-a": {"id": "voice-a"},
                "model-b:voice-b": {"id": "voice-b"},
            },
            "catalogue": {
                "source": "runtime",
                "scope": "service",
                "service_id": "audio_cpp",
                "checked_at": None,
                "complete": True,
                "error": None,
            },
        }
    )
    application.list_voices.return_value = {"items": []}
    runtime = SimpleNamespace(require_application=lambda: application)
    result = tts_catalog(
        runtime,
        TtsCatalogInput(service_id="AUDIO-CPP", model="model-a", detail="full"),
        _for_configuration=True,
    )
    application.tts_catalog.assert_called_once_with(
        service_id="audio_cpp",
        view="full",
        model="model-a",
    )
    row = result["services"][0]
    assert row["models"] == ["model-a", "model-b"]
    assert row["model_catalog"] == [{"id": "model-a"}]
    assert row["voice_catalogues"] == {"model-a": ["voice-a"]}
    assert row["voice_metadata"] == {"model-a:voice-a": {"id": "voice-a"}}
    assert row["catalogue"]["complete"] is True


def test_configure_tts_keeps_chosen_model_and_voice_when_style_changes():
    with tempfile.TemporaryDirectory() as directory:
        runtime, application = _runtime(Path(directory))
        application.services = [
            {
                "id": "openai",
                "adapter": "openai",
                "available": True,
                "models": ["m-default", "m-chosen"],
                "default_model": "m-default",
                "voices": ["alloy", "nova"],
                "default_voice": "alloy",
                "generation_prompt_models": ["m-default", "m-chosen"],
            }
        ]
        application.settings_override = {
            "service": "openai",
            "tts_service": "openai",
            "model": "m-chosen",
            "xtts_model": "m-chosen",
            "voice": "nova",
            "speaker": "nova",
        }
        outcome = configure_tts(
            runtime,
            ConfigureTtsInput(
                session_id="session-1",
                service_id="openai",
                style_instructions="Calm and clear",
                expected_revision=4,
                idempotency_key="keep-style-1",
            ),
        )
        update = next(call for call in application.calls if call[0] == "update_session_settings")[
            1
        ]["value"]
        assert update["model"] == "m-chosen"
        assert update["xtts_model"] == "m-chosen"
        assert update["voice"] == "nova"
        assert update["speaker"] == "nova"
        assert update["generation_prompt"] == "Calm and clear"
        assert outcome.result["selection"]["model"] == "m-chosen"
        assert outcome.result["selection"]["voice"] == "nova"
        assert outcome.result["selection"]["model_origin"] == "session"
        assert outcome.result["selection"]["voice_origin"] == "session"
        assert outcome.result["selection"]["defaults_applied"] == []

        application.services.append(
            {
                "id": "gemini",
                "adapter": "gemini",
                "available": True,
                "models": ["g-model"],
                "default_model": "g-model",
                "voices": ["Aoede"],
                "default_voice": "Aoede",
            }
        )
        application.calls.clear()
        changed = configure_tts(
            runtime,
            ConfigureTtsInput(
                session_id="session-1",
                service_id="gemini",
                expected_revision=5,
                idempotency_key="change-service-1",
            ),
        )
        update = next(call for call in application.calls if call[0] == "update_session_settings")[
            1
        ]["value"]
        assert update["model"] == "g-model"
        assert update["voice"] == "Aoede"
        assert changed.result["selection"]["model_origin"] == "default"
        assert changed.result["selection"]["voice_origin"] == "default"
        assert set(changed.result["selection"]["defaults_applied"]) == {"model", "voice"}


def test_a_search_for_a_model_asks_for_the_details_of_that_model():
    row = {
        "id": "openai",
        "name": "OpenAI",
        "models": ["first", "second"],
        "default_model": "first",
    }
    details = {name: {"id": name, "voice_mode": "prebuilt"} for name in row["models"]}

    def catalogue(**arguments):
        model = arguments.get("model")
        return _tts_catalog_payload({**row, "model_catalog": [details[model]]} if model else row)

    application = mock.Mock()
    application.tts_catalog.side_effect = catalogue
    application.list_voices.return_value = {"items": []}
    runtime = SimpleNamespace(require_application=lambda: application)
    for query, model in (("second", "second"), ("open", "first"), ("first", "first")):
        result = tts_catalog(runtime, TtsCatalogInput(query=query, detail="full"))
        assert [item["id"] for item in result["services"][0]["model_catalog"]] == [model]


def test_the_default_voice_of_a_service_is_not_every_models_voice():
    service = {
        "default_voice": "Ava",
        "default_voices": {"flash": "Nova"},
        "voices": ["Ava", "Nova"],
        "voice_catalogues": {"flash": ["Nova", "Orion"]},
    }
    assert not _voice_is_valid_for_model(service, {}, "azure", "flash", "Ava")
    assert _voice_is_valid_for_model(service, {}, "azure", "flash", "Orion")
    assert _voice_is_valid_for_model(service, {}, "azure", "standard", "Ava")
