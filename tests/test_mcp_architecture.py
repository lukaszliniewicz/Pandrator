import ast
import inspect
import json
import subprocess
import sys
import tempfile
import textwrap
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import cast, get_args

from pydantic import ValidationError

from pandrator_mcp import __version__
from pandrator_mcp.catalog import ACTION_CATALOG, RiskClass
from pandrator_mcp.clients.application import (
    _PASSTHROUGH_ERROR_CODES,
    ApplicationClient,
)
from pandrator_mcp.context import McpRuntime
from pandrator_mcp.credentials import (
    APPROVED_CREDENTIAL_BACKENDS,
    CredentialReference,
    CredentialResolver,
    EnvironmentCredentialBackend,
)
from pandrator_mcp.errors import (
    CredentialResolutionError,
    FailureCode,
    PandratorMcpError,
    TargetResolutionError,
)
from pandrator_mcp.network_policy import NetworkPolicy, TargetMode
from pandrator_mcp.schemas import (
    TOOL_INPUT_MODELS,
    ManagerDesiredComponentInput,
    PlanWorkflowInput,
    SystemStatusInput,
    UpdateSessionSettingsInput,
)
from pandrator_mcp.targets import TargetProfile, TargetRegistry
from pandrator_mcp.tools.sessions import (
    _safe_setting_value,
    _workflow_projection,
)
from pandrator_mcp.tools.system import system_status

ROOT = Path(__file__).resolve().parents[1]
MCP_ROOT = ROOT / "pandrator_mcp"


class McpArchitectureTests(unittest.TestCase):
    def test_package_imports_without_pandrator_application_runtime(self):
        probe = textwrap.dedent("""
            import asyncio
            import contextlib
            import importlib.abc
            import io
            import runpy
            import sys
            from pathlib import Path

            class HideApplication(importlib.abc.MetaPathFinder):
                def find_spec(self, fullname, path=None, target=None):
                    if fullname.split('.')[0] in {'pandrator', 'sqlalchemy'}:
                        raise ModuleNotFoundError(fullname, name=fullname)

            sys.meta_path.insert(0, HideApplication())
            sys.path.insert(0, sys.argv[1])
            from pandrator_mcp.schemas import MultilingualSetup
            from pandrator_mcp.server import build_server
            from pandrator_mcp.context import build_runtime
            from pandrator_mcp.settings import McpSettings
            from mcp import Client

            assert MultilingualSetup(target_languages=[' PT_br ']).target_languages == ['pt-br']
            runtime = build_runtime(McpSettings(
                target_name='unconfigured',
                configuration_path=Path.cwd() / 'absent.json',
            ))

            async def registered_tools():
                async with Client(build_server(runtime), raise_exceptions=True) as client:
                    tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                    for name in ('pandrator_create_session', 'pandrator_update_session'):
                        assert 'multilingual_setup' in tools[name].input_schema['properties']

            asyncio.run(registered_tools())
            sys.argv = ['pandrator-mcp', '--help']
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                try:
                    runpy.run_module('pandrator_mcp', run_name='__main__')
                except SystemExit as error:
                    assert error.code == 0, error.code
                else:
                    raise AssertionError('CLI help did not exit')
            assert 'usage:' in output.getvalue()
            assert not any(name.split('.')[0] in {'pandrator', 'sqlalchemy'} for name in sys.modules)
        """)
        with tempfile.TemporaryDirectory() as root:
            result = subprocess.run(
                [sys.executable, "-I", "-c", probe, str(ROOT)],
                cwd=root,
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
        self.assertEqual(0, result.returncode, result.stderr)

    def test_package_has_no_forbidden_application_imports(self):
        found = []
        for path in MCP_ROOT.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = {item.name for item in node.names}
                elif isinstance(node, ast.ImportFrom):
                    names = {str(node.module or "")}
                else:
                    continue
                overlap = {
                    name for name in names if name == "pandrator" or name.startswith("pandrator.")
                }
                if overlap:
                    found.append((path.relative_to(ROOT), sorted(overlap)))
        self.assertEqual([], found)

    def test_sdk_and_package_versions_are_exactly_pinned(self):
        payload = tomllib.loads((MCP_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(__version__, payload["project"]["version"])
        self.assertIn("mcp==2.4.1", payload["project"]["dependencies"])
        server_source = (MCP_ROOT / "server.py").read_text(encoding="utf-8")
        self.assertIn("from mcp.server import MCPServer", server_source)
        self.assertNotIn("FastMCP", server_source)

    def test_passthrough_downstream_failures_are_typed(self):
        self.assertEqual(
            set(),
            _PASSTHROUGH_ERROR_CODES - set(get_args(FailureCode)),
        )

    def test_setuptools_wheels_exclude_cached_bytecode(self):
        for package_root in (MCP_ROOT, ROOT / "pandrator_manager"):
            payload = tomllib.loads((package_root / "pyproject.toml").read_text(encoding="utf-8"))
            excluded = payload["tool"]["setuptools"]["exclude-package-data"]["*"]
            self.assertIn("__pycache__/*", excluded)
            self.assertIn("*.py[cod]", excluded)

    def test_application_client_never_uses_raw_job_creation(self):
        source = "\n".join(
            inspect.getsource(owner)
            for owner in ApplicationClient.__mro__
            if owner.__module__.startswith("pandrator_mcp.clients.")
        )
        self.assertNotIn("/api/v1/jobs", source)
        self.assertNotIn("session.post(", source)
        self.assertIn("/api/v1/work", source)

    def test_tool_inputs_cannot_supply_connections_or_credentials(self):
        forbidden_fields = {
            "application_origin",
            "base_url",
            "ca_bundle",
            "connection",
            "connection_target",
            "credential",
            "credential_reference",
            "host",
            "origin",
            "port",
            "proxy",
            "proxy_origin",
            "secret",
            "target",
            "target_name",
            "token",
            "url",
            "workspace",
        }
        for model in TOOL_INPUT_MODELS:
            forbidden = set(forbidden_fields)
            if model.__name__ == "VoiceCatalogInput":
                forbidden.remove("origin")
            elif model.__name__ == "ImportAudioReferenceInput":
                self.assertEqual(
                    get_args(model.model_fields["target"].annotation),
                    ("sound", "voice_reference"),
                )
                forbidden.remove("target")
            elif model.__name__ == "ImportSourceUrlInput":
                # A public http(s) source URL is the subject of this import; it is
                # never a configured application origin, proxy or credential.
                self.assertEqual(model.model_fields["url"].metadata[0].min_length, 8)
                forbidden.remove("url")
            self.assertTrue(
                forbidden.isdisjoint(model.model_fields),
                f"{model.__name__}: {set(model.model_fields) & forbidden}",
            )
        with self.assertRaises(ValidationError):
            PlanWorkflowInput(
                session_id="session",
                overrides={
                    "tts": {
                        "base_url": "https://untrusted.example",
                    }
                },
            )
        with self.assertRaises(ValidationError):
            UpdateSessionSettingsInput(
                session_id="session",
                section="tts",
                expected_revision=0,
                value={
                    "nested": {
                        "credential_reference": "keyring/account",
                    }
                },
                idempotency_key="settings:test",
            )
        with self.assertRaises(ValidationError):
            ManagerDesiredComponentInput.model_validate(
                {
                    "component_id": "pandrator",
                    "options": {
                        "nested": {
                            "command": "powershell -EncodedCommand ...",
                        }
                    },
                }
            )
        with self.assertRaises(ValidationError):
            PlanWorkflowInput(
                session_id="session",
                overrides={
                    "provider": {
                        "nested": {
                            "api_key": "must-not-enter-model-tools",
                        }
                    }
                },
            )

    def test_clients_accept_opaque_bindings_not_raw_endpoints(self):
        parameters = inspect.signature(ApplicationClient.__init__).parameters
        self.assertIn("binding", parameters)
        for forbidden in (
            "origin",
            "base_url",
            "url",
            "host",
            "proxy",
            "token",
        ):
            self.assertNotIn(forbidden, parameters)

    def test_optional_manager_context_degrades_without_losing_app_status(self):
        class Application:
            @staticmethod
            def health():
                return {"status": "ok", "version": "0.6.0"}

            @staticmethod
            def identity():
                return {
                    "application_version": "0.6.0",
                    "api_version": "v1",
                    "protocol_version": "v1",
                }

            @staticmethod
            def capabilities():
                return {"ffmpeg": {"available": True}}

            @staticmethod
            def openapi():
                return {"openapi": "3.1.0", "paths": {}}

        class Manager:
            @staticmethod
            def status():
                raise PandratorMcpError(
                    "scope_denied",
                    "The principal lacks manager.read.",
                )

        application = Application()
        runtime = SimpleNamespace(
            require_application=lambda: application,
            manager=Manager(),
            profile=SimpleNamespace(mode=TargetMode.PRIVATE_NETWORK),
            compatible=None,
        )
        # This partial runtime double supplies only the ports exercised below.
        outcome = system_status(
            cast(McpRuntime, runtime),
            SystemStatusInput(
                include_capabilities=True,
                include_manager=True,
            ),
        )
        self.assertEqual("ok", outcome.result["health"]["status"])
        self.assertFalse(outcome.result["manager"]["available"])
        self.assertEqual(
            "scope_denied",
            outcome.result["manager"]["error"]["code"],
        )
        self.assertEqual(["scope_denied"], [item.code for item in outcome.warnings])

    def test_session_tool_results_remove_paths_connections_and_metadata(self):
        workflow = _workflow_projection(
            {
                "session_id": "session",
                "workflow_kind": "audiobook",
                "revision": 3,
                "stages": [
                    {
                        "key": "prepare_text",
                        "status": "completed",
                        "detail": "raw downstream detail",
                        "artifact": {
                            "id": "artifact",
                            "relative_path": "sessions/private/file.txt",
                            "metadata_json": {
                                "token": "must-not-leak",
                            },
                            "kind": "text",
                        },
                        "artifacts": [
                            {
                                "id": "artifact",
                                "relative_path": "private/file.txt",
                                "metadata_json": {
                                    "api_key": "must-not-leak",
                                },
                            }
                        ],
                    }
                ],
            }
        )
        serialized = json.dumps(workflow)
        self.assertNotIn("relative_path", serialized)
        self.assertNotIn("metadata_json", serialized)
        self.assertNotIn("raw downstream detail", serialized)
        safe = _safe_setting_value(
            {
                "model": "voice-model",
                "nested": {
                    "api_base": "https://private.example",
                    "credential_reference": "keyring/account",
                    "temperature": 0.3,
                },
            }
        )
        self.assertEqual(
            {
                "model": "voice-model",
                "nested": {"temperature": 0.3},
            },
            safe,
        )

    def test_only_bounded_retry_safe_mutations_are_enabled(self):
        mutating = [action for action in ACTION_CATALOG.list() if action.risk != RiskClass.READ]
        self.assertGreaterEqual(len(mutating), 5)
        self.assertEqual(
            {
                "pandrator_adopt_performance_plan",
                "pandrator_apply_speech_selection",
                "pandrator_apply_speech_selection_batch",
                "pandrator_create_pronunciation",
                "pandrator_delete_pronunciation",
                "pandrator_create_comparison_export",
                "pandrator_create_project_link",
                "pandrator_revoke_project_link",
                "pandrator_configure_public_sharing",
                "pandrator_review_link_submission",
                "pandrator_assemble_generation_run",
                "pandrator_analyse_performance_plan",
                "pandrator_attach_existing_source",
                "pandrator_cancel_work",
                "pandrator_select_workflow_input",
                "pandrator_terminate_dispatch_run",
                "pandrator_terminate_media_edit_dispatch_run",
                "pandrator_terminate_source_cleaning_dispatch_run",
                "pandrator_terminate_speech_optimization_dispatch_run",
                "pandrator_claim_dispatch_batch",
                "pandrator_claim_media_edit_dispatch_batch",
                "pandrator_claim_performance_batch",
                "pandrator_claim_source_cleaning_dispatch_batch",
                "pandrator_claim_speech_optimization_dispatch_batch",
                "pandrator_configure_tts",
                "pandrator_configure_audiobook",
                "pandrator_configure_voice_setup",
                "pandrator_configure_speech_optimization",
                "pandrator_refresh_tts_catalog",
                "pandrator_setup_designed_voice",
                "pandrator_design_google_voice",
                "pandrator_recast_voices",
                "pandrator_undo_recast",
                "pandrator_control_runtime",
                "pandrator_create_dispatch_run",
                "pandrator_create_media_edit_dispatch_run",
                "pandrator_create_performance_plan",
                "pandrator_create_source_cleaning_dispatch_run",
                "pandrator_create_speech_optimization_dispatch_run",
                "pandrator_create_session",
                "pandrator_create_workspace",
                "pandrator_rename_workspace",
                "pandrator_set_workspace_member_role",
                "pandrator_remove_workspace_member",
                "pandrator_leave_workspace",
                "pandrator_archive_workspace",
                "pandrator_restore_workspace",
                "pandrator_invite_workspace_user",
                "pandrator_revoke_workspace_invitation",
                "pandrator_accept_workspace_invitation",
                "pandrator_decline_workspace_invitation",
                "pandrator_enable_collaboration",
                "pandrator_recover_workspace_manager",
                "pandrator_copy_current_project",
                "pandrator_grant_project_view",
                "pandrator_revoke_project_view",
                "pandrator_create_user",
                "pandrator_update_user",
                "pandrator_issue_user_password_reset",
                "pandrator_create_text_source",
                "pandrator_generate_sound",
                "pandrator_create_translation_branches",
                "pandrator_patch_translation_project_settings",
                "pandrator_create_translation_branch_hold",
                "pandrator_release_translation_branch_hold",
                "pandrator_create_translation_project",
                "pandrator_preview_translation_project_operation",
                "pandrator_retry_translation_project_operation_preview",
                "pandrator_execute_translation_project_operation",
                "pandrator_cancel_translation_project_operation",
                "pandrator_request_translation_project_export_bundle",
                "pandrator_delete_output",
                "pandrator_delete_session_permanently",
                "pandrator_execute_component_plan",
                "pandrator_execute_workflow_plan",
                "pandrator_download_artifact",
                "pandrator_edit_performance_plan",
                "pandrator_import_local_source",
                "pandrator_import_source_url",
                "pandrator_import_audio_reference",
                "pandrator_import_subtitles",
                "pandrator_fork_session",
                "pandrator_inspect_source_cleaning_dispatch_extraction",
                "pandrator_patch_subtitle_cues",
                "pandrator_patch_subtitle_passages",
                "pandrator_plan_export_variant",
                "pandrator_plan_workflow",
                "pandrator_patch_session_settings",
                "pandrator_prepare_media_edit",
                "pandrator_project_sounds",
                "pandrator_prepare_speech_plan",
                "pandrator_propose_media_edit",
                "pandrator_regenerate_segments",
                "pandrator_repair_generation_timing",
                "pandrator_render_media_edit",
                "pandrator_restore_session",
                "pandrator_refine_media_edit_boundary",
                "pandrator_release_dispatch_batch",
                "pandrator_release_media_edit_dispatch_batch",
                "pandrator_release_performance_batch",
                "pandrator_release_source_cleaning_dispatch_batch",
                "pandrator_release_speech_optimization_dispatch_batch",
                "pandrator_request_subtitle_evidence",
                "pandrator_renew_dispatch_batch",
                "pandrator_renew_media_edit_dispatch_batch",
                "pandrator_renew_performance_batch",
                "pandrator_renew_source_cleaning_dispatch_batch",
                "pandrator_renew_speech_optimization_dispatch_batch",
                "pandrator_replace_subtitle_text",
                "pandrator_resolve_subtitle_evidence",
                "pandrator_review_speech_plan",
                "pandrator_revise_speech_block_plan",
                "pandrator_revise_speech_block_plan_batch",
                "pandrator_generate_speech_plan",
                "pandrator_adopt_subtitle_source",
                "pandrator_select_take",
                "pandrator_submit_dispatch_batch",
                "pandrator_submit_media_edit_dispatch_batch",
                "pandrator_submit_performance_batch",
                "pandrator_submit_source_cleaning_dispatch_batch",
                "pandrator_submit_speech_optimization_dispatch_batch",
                "pandrator_update_generation_segment",
                "pandrator_update_generation_segments",
                "pandrator_update_generation_controls",
                "pandrator_update_media_edit",
                "pandrator_update_session",
                "pandrator_update_session_settings",
                "pandrator_update_session_trash_policy",
                "pandrator_update_pronunciation",
                "pandrator_sound_library",
                "pandrator_source_left_out",
                "pandrator_update_voice_metadata",
                "pandrator_create_voice",
                "pandrator_promote_voice_design",
                "pandrator_import_voice_reference",
                "pandrator_transcribe_voice_sample",
                "pandrator_review_voice_transcript",
                "pandrator_publish_voice",
                "pandrator_unpublish_voice",
                "pandrator_audition_voice",
                "pandrator_create_voice_collection",
                "pandrator_update_voice_collection",
                "pandrator_update_catalog_voice_metadata",
                "pandrator_trash_session",
                "pandrator_transcribe",
                "pandrator_transcription_cancel",
                "pandrator_transcription_delete",
            },
            {action.name for action in mutating if action.enabled},
        )
        self.assertTrue(
            all(
                action.requires_idempotency
                or action.name
                in {
                    "pandrator_download_artifact",
                    # These operations are naturally idempotent by resource ID.
                    "pandrator_transcription_cancel",
                    "pandrator_transcription_delete",
                    # Revision-guarded voice metadata writes have no idempotency contract.
                    "pandrator_update_voice_metadata",
                    # Revision-guarded hold release has no idempotency contract.
                    "pandrator_release_translation_branch_hold",
                    # Session trash/restore and output removal have no backend
                    # idempotency contract; resource IDs and revision guards
                    # bound their retries.
                    "pandrator_trash_session",
                    "pandrator_restore_session",
                    "pandrator_delete_output",
                    # Revision plus a preview-bound impact token fences purge;
                    # the endpoint does not accept an Idempotency-Key.
                    "pandrator_delete_session_permanently",
                    # The current policy revision fences this write.
                    "pandrator_update_session_trash_policy",
                    # Pronunciation writes use duplicate/version guards;
                    # saved-plan writes lack replay keys and need state inspection.
                    "pandrator_create_pronunciation",
                    "pandrator_update_pronunciation",
                    "pandrator_delete_pronunciation",
                    "pandrator_plan_workflow",
                    "pandrator_plan_export_variant",
                    # Saved previews produce fresh bounded resources, so callers
                    # inspect their result before repeating creation.
                    "pandrator_preview_translation_project_operation",
                    "pandrator_retry_translation_project_operation_preview",
                    # Current workspace/invitation/project revisions fence these
                    # commands; their contracts do not accept a replay key.
                    "pandrator_rename_workspace",
                    "pandrator_set_workspace_member_role",
                    "pandrator_remove_workspace_member",
                    "pandrator_leave_workspace",
                    "pandrator_archive_workspace",
                    "pandrator_restore_workspace",
                    "pandrator_revoke_workspace_invitation",
                    "pandrator_accept_workspace_invitation",
                    "pandrator_decline_workspace_invitation",
                    "pandrator_enable_collaboration",
                    "pandrator_recover_workspace_manager",
                    "pandrator_grant_project_view",
                    "pandrator_revoke_project_view",
                    # Project-link revocation and public-sharing changes are
                    # fenced by the current project/settings revision.
                    "pandrator_revoke_project_link",
                    "pandrator_configure_public_sharing",
                    # Issuing a reset intentionally rotates the one-use proof.
                    # It must not cache/replay the secret or be retried blindly.
                    "pandrator_issue_user_password_reset",
                    # Refresh is a bounded repeatable provider probe, so it
                    # intentionally has no admission idempotency key.
                    "pandrator_refresh_tts_catalog",
                    # The source-download route enqueues a job and accepts no
                    # replay key; each accepted call is a separate managed source.
                    "pandrator_import_source_url",
                }
                for action in mutating
            )
        )
        self.assertTrue(ACTION_CATALOG.get("pandrator_execute_workflow_plan").requires_confirmation)
        self.assertTrue(ACTION_CATALOG.get("pandrator_plan_workflow").enabled)
        self.assertTrue(ACTION_CATALOG.get("pandrator_plan_component_change").enabled)
        self.assertTrue(
            all(action.enabled for action in ACTION_CATALOG.list() if not action.mutating)
        )

    def test_every_operation_the_tools_name_is_in_the_api(self):
        # The doctor tells from these which tools an older application cannot serve.
        document = json.loads((Path(__file__).parents[1] / "openapi.json").read_text("utf-8"))
        offered = {
            operation["operationId"]: method.upper()
            for methods in document["paths"].values()
            for method, operation in methods.items()
            if isinstance(operation, dict) and "operationId" in operation
        }
        named = {
            action.downstream_operation_id: action.method
            for action in ACTION_CATALOG.list()
            if action.downstream_operation_id
        }
        self.assertGreater(len(named), 150)
        self.assertEqual(named, {name: offered.get(name) for name in named})

    def test_translation_project_export_catalog_matches_authenticated_routes(self):
        manifest = ACTION_CATALOG.get("pandrator_get_translation_project_export_manifest")
        self.assertEqual(RiskClass.READ, manifest.risk)
        self.assertEqual("app.read", manifest.required_scope)
        self.assertEqual("getTranslationProjectExportManifest", manifest.downstream_operation_id)
        self.assertEqual("GET", manifest.method)
        self.assertEqual(
            "/api/v1/translation-project-operations/{operationId}/exports/manifest",
            manifest.path,
        )
        self.assertFalse(manifest.requires_idempotency)

        bundle = ACTION_CATALOG.get("pandrator_request_translation_project_export_bundle")
        self.assertEqual(RiskClass.RUN, bundle.risk)
        self.assertEqual("app.run", bundle.required_scope)
        self.assertEqual("requestTranslationProjectExportBundle", bundle.downstream_operation_id)
        self.assertEqual("POST", bundle.method)
        self.assertEqual(
            "/api/v1/translation-project-operations/{operationId}/exports/bundle",
            bundle.path,
        )
        self.assertTrue(bundle.requires_idempotency)
        self.assertEqual(
            ACTION_CATALOG.get("pandrator_create_translation_branches").requires_confirmation,
            bundle.requires_confirmation,
        )

    def test_manager_automation_contract_is_versioned_and_audience_bound(self):
        contract = json.loads(
            (MCP_ROOT / "contracts" / "manager-automation-v1.openapi.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual("3.1.0", contract["openapi"])
        self.assertEqual(
            "1.0.0-contract",
            contract["info"]["version"],
        )
        operations = {
            operation["operationId"]
            for path in contract["paths"].values()
            for operation in path.values()
        }
        self.assertIn("createManagerAutomationEnrollmentGrant", operations)
        self.assertIn("exchangeManagerAutomationEnrollmentGrant", operations)
        token = contract["components"]["schemas"]["AutomationTokenResponse"]
        self.assertTrue(token["properties"]["access_token"]["writeOnly"])
        self.assertEqual(
            "pandrator-manager-recovery",
            token["properties"]["audience"]["const"],
        )


class McpTargetPolicyTests(unittest.TestCase):
    @staticmethod
    def policy(*addresses: str) -> NetworkPolicy:
        return NetworkPolicy(lambda _host, _port: tuple(addresses))

    def test_external_https_accepts_only_public_addresses(self):
        profile = TargetProfile(
            name="public",
            mode=TargetMode.EXTERNAL_HTTPS,
            application_origin="https://pandrator.example",
        )
        resolved = TargetRegistry(
            [profile],
            network_policy=self.policy("8.8.8.8"),
        ).resolve("public")
        self.assertEqual("public", resolved.application.zone.value)

        with self.assertRaises(TargetResolutionError):
            TargetRegistry(
                [profile],
                network_policy=self.policy("192.168.1.20"),
            ).resolve("public")
        with self.assertRaises(TargetResolutionError):
            TargetRegistry(
                [profile],
                network_policy=self.policy("8.8.8.8", "192.168.1.20"),
            ).resolve("public")

    def test_private_target_requires_cidr_and_explicit_http_consent(self):
        with self.assertRaises(ValidationError):
            TargetProfile(
                name="lan",
                mode=TargetMode.PRIVATE_NETWORK,
                application_origin="http://pandrator.home",
                allowed_private_cidrs=("192.168.0.0/16",),
            )
        profile = TargetProfile(
            name="lan",
            mode=TargetMode.PRIVATE_NETWORK,
            application_origin="http://pandrator.home",
            allowed_private_cidrs=("192.168.0.0/16",),
            allow_insecure_private_network=True,
        )
        resolved = TargetRegistry(
            [profile],
            network_policy=self.policy("192.168.10.22"),
        ).resolve("lan")
        self.assertEqual("private", resolved.application.zone.value)
        with self.assertRaises(TargetResolutionError):
            TargetRegistry(
                [profile],
                network_policy=self.policy("10.0.0.8"),
            ).resolve("lan")
        with self.assertRaises(ValidationError):
            TargetProfile(
                name="overbroad",
                mode=TargetMode.PRIVATE_NETWORK,
                application_origin="https://pandrator.home",
                allowed_private_cidrs=("0.0.0.0/0",),
            )

    def test_local_target_rejects_proxy_configuration(self):
        with self.assertRaises(ValidationError):
            TargetProfile(
                name="local-proxy",
                mode=TargetMode.LOCAL_MANAGED,
                workspace="C:/Pandrator",
                proxy_origin="http://127.0.0.1:3128",
            )

    def test_local_manager_discovery_must_stay_on_loopback(self):
        profile = TargetProfile(
            name="local",
            mode=TargetMode.LOCAL_MANAGED,
            workspace="C:/Pandrator",
        )
        resolved = TargetRegistry(
            [profile],
            network_policy=self.policy("127.0.0.1"),
            local_discovery=lambda _profile: (
                "http://127.0.0.1:8097",
                "manager-id",
            ),
        ).resolve("local")
        self.assertEqual("loopback", resolved.application.zone.value)
        with self.assertRaises(TargetResolutionError):
            TargetRegistry(
                [profile],
                network_policy=self.policy("192.168.1.20"),
                local_discovery=lambda _profile: (
                    "http://pandrator.home:8097",
                    "manager-id",
                ),
            ).resolve("local")

    def test_metadata_and_plain_http_recovery_are_rejected(self):
        profile = TargetProfile(
            name="external",
            mode=TargetMode.EXTERNAL_HTTPS,
            application_origin="https://pandrator.example",
        )
        with self.assertRaises(TargetResolutionError):
            TargetRegistry(
                [profile],
                network_policy=self.policy("169.254.169.254"),
            ).resolve("external")
        with self.assertRaises(ValidationError):
            TargetProfile(
                name="recovery",
                mode=TargetMode.PRIVATE_NETWORK,
                application_origin="https://pandrator.home",
                manager_recovery_origin="http://manager.home",
                allowed_private_cidrs=("192.168.0.0/16",),
            )

    def test_only_approved_credential_backends_resolve(self):
        resolver = CredentialResolver(
            (EnvironmentCredentialBackend(environment={"PANDRATOR_TEST_TOKEN": "sensitive-value"}),)
        )
        reference = CredentialReference(
            backend="environment",
            reference="PANDRATOR_TEST_TOKEN",
            audience="application",
        )
        secret = resolver.resolve(reference, audience="application")
        self.assertEqual("sensitive-value", secret.reveal())
        self.assertNotIn("sensitive-value", repr(secret))
        self.assertEqual({"environment", "keyring"}, APPROVED_CREDENTIAL_BACKENDS)

        with self.assertRaises(CredentialResolutionError):
            resolver.resolve(
                CredentialReference(
                    backend="file",
                    reference="C:/secrets/token",
                    audience="application",
                ),
                audience="application",
            )
        with self.assertRaises(CredentialResolutionError):
            resolver.resolve(reference, audience="manager_recovery")


if __name__ == "__main__":
    unittest.main()
