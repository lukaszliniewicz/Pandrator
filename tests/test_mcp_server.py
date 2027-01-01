import json
import sys
import tempfile
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator

try:
    from mcp import Client, ClientSession, StdioServerParameters, stdio_client
except ImportError:
    Client = None
    ClientSession = None
    StdioServerParameters = None
    stdio_client = None

from pandrator_mcp import __version__
from pandrator_mcp.catalog import ACTION_CATALOG, RiskClass
from pandrator_mcp.context import build_runtime
from pandrator_mcp.project_copy_actions import PROJECT_COPY_OPERATIONS
from pandrator_mcp.project_sharing_actions import PROJECT_SHARING_OPERATIONS
from pandrator_mcp.public_link_actions import PUBLIC_LINK_OPERATIONS
from pandrator_mcp.schemas.e2e import ListGenerationRunsInput
from pandrator_mcp.schemas.generation import (
    AssembleGenerationRunInput,
    ListGenerationSegmentsInput,
    RegenerateSegmentsInput,
    ReviseSpeechBlockPlanInput,
    SelectTakeInput,
    UpdateGenerationSegmentInput,
)
from pandrator_mcp.schemas.generation_controls import (
    GetGenerationControlsInput,
    UpdateGenerationControlsInput,
)
from pandrator_mcp.schemas.voice_metadata import UpdateVoiceMetadataInput
from pandrator_mcp.server import build_server
from pandrator_mcp.settings import McpSettings
from pandrator_mcp.workspace_actions import WORKSPACE_OPERATIONS


@unittest.skipIf(Client is None, "The standalone MCP SDK dependency is not installed.")
class McpServerContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_read_only_tools_and_static_guidance_over_in_memory_transport(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = build_runtime(
                McpSettings(
                    target_name="unconfigured",
                    configuration_path=Path(directory) / "missing-targets.json",
                )
            )
            server = build_server(runtime)
            async with Client(server, mode="auto", raise_exceptions=True) as client:
                self.assertEqual("2026-07-28", client.protocol_version)
                self.assertEqual(__version__, client.server_info.version)
                self.assertEqual(
                    ["2026-07-28"],
                    client.session.discover_result.supported_versions,
                )
                listed = await client.list_tools()
                self.assertEqual(0, listed.ttl_ms)
                self.assertEqual("private", listed.cache_scope)
                self.assertEqual(
                    {"name": "Pandrator", "version": __version__},
                    listed.meta["io.modelcontextprotocol/serverInfo"],
                )
                names = sorted(tool.name for tool in listed.tools)
                self.assertEqual(
                    sorted(
                        [
                            *(operation.name for operation in WORKSPACE_OPERATIONS),
                            *(operation.name for operation in PROJECT_SHARING_OPERATIONS),
                            *(operation.name for operation in PROJECT_COPY_OPERATIONS),
                            *(operation.name for operation in PUBLIC_LINK_OPERATIONS),
                            "pandrator_list_users",
                            "pandrator_create_user",
                            "pandrator_update_user",
                            "pandrator_issue_user_password_reset",
                            "pandrator_fork_session",
                            "pandrator_get_translation_project",
                            "pandrator_create_translation_project",
                            "pandrator_create_translation_branches",
                            "pandrator_patch_translation_project_settings",
                            "pandrator_create_translation_branch_hold",
                            "pandrator_release_translation_branch_hold",
                            "pandrator_list_translation_branch_holds",
                            "pandrator_list_translation_branch_outputs",
                            "pandrator_preview_translation_project_operation",
                            "pandrator_get_translation_project_operation",
                            "pandrator_execute_translation_project_operation",
                            "pandrator_cancel_translation_project_operation",
                            "pandrator_retry_translation_project_operation_preview",
                            "pandrator_get_translation_project_export_manifest",
                            "pandrator_request_translation_project_export_bundle",
                            "pandrator_audition_voice",
                            "pandrator_adopt_performance_plan",
                            "pandrator_apply_speech_selection_batch",
                            "pandrator_analyse_performance_plan",
                            "pandrator_claim_performance_batch",
                            "pandrator_create_performance_plan",
                            "pandrator_edit_performance_plan",
                            "pandrator_get_performance_plan",
                            "pandrator_list_performance_plans",
                            "pandrator_preview_performance_plan",
                            "pandrator_release_performance_batch",
                            "pandrator_renew_performance_batch",
                            "pandrator_submit_performance_batch",
                            "pandrator_adopt_subtitle_source",
                            "pandrator_assemble_generation_run",
                            "pandrator_attach_existing_source",
                            "pandrator_browse_local_sources",
                            "pandrator_cancel_work",
                            "pandrator_claim_dispatch_batch",
                            "pandrator_claim_media_edit_dispatch_batch",
                            "pandrator_claim_source_cleaning_dispatch_batch",
                            "pandrator_claim_speech_optimization_dispatch_batch",
                            "pandrator_configure_tts",
                            "pandrator_control_runtime",
                            "pandrator_create_voice",
                            "pandrator_create_voice_collection",
                            "pandrator_create_comparison_export",
                            "pandrator_create_dispatch_run",
                            "pandrator_create_media_edit_dispatch_run",
                            "pandrator_create_session",
                            "pandrator_create_pronunciation",
                            "pandrator_delete_output",
                            "pandrator_delete_pronunciation",
                            "pandrator_delete_session_permanently",
                            "pandrator_create_source_cleaning_dispatch_run",
                            "pandrator_create_speech_optimization_dispatch_run",
                            "pandrator_create_text_source",
                            "pandrator_describe_parameters",
                            "pandrator_design_google_voice",
                            "pandrator_download_artifact",
                            "pandrator_execute_component_plan",
                            "pandrator_execute_workflow_plan",
                            "pandrator_explain_system",
                            "pandrator_generate_speech_plan",
                            "pandrator_generate_sound",
                            "pandrator_get_generation_controls",
                            "pandrator_get_generation_operation",
                            "pandrator_get_generation_run_coverage",
                            "pandrator_get_audiobook_setup",
                            "pandrator_configure_audiobook",
                            "pandrator_preview_speech_segment",
                            "pandrator_preview_speech_selection",
                            "pandrator_preview_speech_selection_batch",
                            "pandrator_get_speech_selection_context",
                            "pandrator_apply_speech_selection",
                            "pandrator_get_capabilities",
                            "pandrator_get_dispatch_run",
                            "pandrator_get_dispatch_preview",
                            "pandrator_get_workflow_inputs",
                            "pandrator_select_workflow_input",
                            "pandrator_terminate_dispatch_run",
                            "pandrator_terminate_media_edit_dispatch_run",
                            "pandrator_terminate_source_cleaning_dispatch_run",
                            "pandrator_terminate_speech_optimization_dispatch_run",
                            "pandrator_get_subtitle_evidence_routes",
                            "pandrator_get_media_edit",
                            "pandrator_get_media_edit_dispatch_run",
                            "pandrator_get_provider_status",
                            "pandrator_get_session",
                            "pandrator_get_session_purge_inspection",
                            "pandrator_get_session_settings",
                            "pandrator_get_session_trash_policy",
                            "pandrator_get_voice_setup",
                            "pandrator_get_source_cleaning_dispatch_run",
                            "pandrator_get_speech_optimization_dispatch_run",
                            "pandrator_get_speech_plan_status",
                            "pandrator_get_subtitle_evidence",
                            "pandrator_get_system_status",
                            "pandrator_get_target_status",
                            "pandrator_get_audio_cpp_catalogue",
                            "pandrator_get_tts_catalog",
                            "pandrator_refresh_tts_catalog",
                            "pandrator_get_voice_capabilities",
                            "pandrator_get_voice_catalog",
                            "pandrator_get_voice_samples",
                            "pandrator_get_work",
                            "pandrator_get_work_log",
                            "pandrator_get_workflow",
                            "pandrator_import_local_source",
                            "pandrator_import_source_url",
                            "pandrator_import_audio_reference",
                            "pandrator_import_voice_reference",
                            "pandrator_import_subtitles",
                            "pandrator_inspect_media_edit_boundary",
                            "pandrator_inspect_source_cleaning_dispatch_extraction",
                            "pandrator_inspect_dispatch_split_boundaries",
                            "pandrator_list_artifacts",
                            "pandrator_list_pronunciations",
                            "pandrator_list_dispatch_runs",
                            "pandrator_list_generation_runs",
                            "pandrator_list_generation_segments",
                            "pandrator_list_media_edit_cuts",
                            "pandrator_list_media_edit_dispatch_runs",
                            "pandrator_list_sessions",
                            "pandrator_list_source_cleaning_dispatch_runs",
                            "pandrator_list_sources",
                            "pandrator_list_speech_optimization_dispatch_runs",
                            "pandrator_list_speech_plan_revisions",
                            "pandrator_list_work",
                            "pandrator_list_voice_collections",
                            "pandrator_manager_doctor",
                            "pandrator_manager_status",
                            "pandrator_patch_session_settings",
                            "pandrator_patch_subtitle_cues",
                            "pandrator_patch_subtitle_passages",
                            "pandrator_plan_component_change",
                            "pandrator_plan_export_variant",
                            "pandrator_plan_media_edit_workflow",
                            "pandrator_plan_orchestrated_workflow",
                            "pandrator_plan_workflow",
                            "pandrator_prepare_media_edit",
                            "pandrator_prepare_speech_plan",
                            "pandrator_promote_voice_design",
                            "pandrator_project_sounds",
                            "pandrator_preview_subtitles",
                            "pandrator_preview_subtitle_passages",
                            "pandrator_preview_recast",
                            "pandrator_preview_undo_recast",
                            "pandrator_preview_session_deletion",
                            "pandrator_propose_media_edit",
                            "pandrator_recommend_next_steps",
                            "pandrator_recast_voices",
                            "pandrator_refine_media_edit_boundary",
                            "pandrator_regenerate_segments",
                            "pandrator_repair_generation_timing",
                            "pandrator_release_dispatch_batch",
                            "pandrator_release_media_edit_dispatch_batch",
                            "pandrator_release_source_cleaning_dispatch_batch",
                            "pandrator_release_speech_optimization_dispatch_batch",
                            "pandrator_render_media_edit",
                            "pandrator_restore_session",
                            "pandrator_renew_dispatch_batch",
                            "pandrator_renew_media_edit_dispatch_batch",
                            "pandrator_renew_source_cleaning_dispatch_batch",
                            "pandrator_renew_speech_optimization_dispatch_batch",
                            "pandrator_replace_subtitle_text",
                            "pandrator_request_subtitle_evidence",
                            "pandrator_resolve_subtitle_evidence",
                            "pandrator_review_speech_plan",
                            "pandrator_revise_speech_block_plan",
                            "pandrator_revise_speech_block_plan_batch",
                            "pandrator_select_take",
                            "pandrator_publish_voice",
                            "pandrator_review_voice_transcript",
                            "pandrator_unpublish_voice",
                            "pandrator_submit_dispatch_batch",
                            "pandrator_submit_media_edit_dispatch_batch",
                            "pandrator_submit_source_cleaning_dispatch_batch",
                            "pandrator_submit_speech_optimization_dispatch_batch",
                            "pandrator_transcribe",
                            "pandrator_transcribe_voice_sample",
                            "pandrator_transcription_cancel",
                            "pandrator_transcription_delete",
                            "pandrator_transcription_get",
                            "pandrator_transcription_result",
                            "pandrator_trash_session",
                            "pandrator_undo_recast",
                            "pandrator_update_generation_segment",
                            "pandrator_update_generation_segments",
                            "pandrator_update_generation_controls",
                            "pandrator_update_catalog_voice_metadata",
                            "pandrator_update_media_edit",
                            "pandrator_update_session",
                            "pandrator_update_session_settings",
                            "pandrator_update_session_trash_policy",
                            "pandrator_update_pronunciation",
                            "pandrator_sound_catalogue",
                            "pandrator_sound_library",
                            "pandrator_source_left_out",
                            "pandrator_update_voice_collection",
                            "pandrator_update_voice_metadata",
                            "pandrator_configure_voice_setup",
                            "pandrator_configure_speech_optimization",
                            "pandrator_setup_designed_voice",
                        ]
                    ),
                    names,
                )
                self.assertEqual(
                    {action.name for action in ACTION_CATALOG.list() if action.enabled},
                    set(names),
                )
                for tool in listed.tools:
                    properties = set(tool.input_schema.get("properties", {}))
                    forbidden_properties = {
                        "credential",
                        "origin",
                        "proxy",
                        "target",
                        "token",
                        "url",
                    }
                    if tool.name == "pandrator_get_voice_catalog":
                        forbidden_properties.remove("origin")
                    elif tool.name == "pandrator_import_audio_reference":
                        self.assertEqual(
                            tool.input_schema["properties"]["target"]["enum"],
                            ["sound", "voice_reference"],
                        )
                        forbidden_properties.remove("target")
                    elif tool.name == "pandrator_import_source_url":
                        # A public http(s) source URL is this tool's subject; the
                        # route rejects any other scheme or a missing host, and the
                        # argument never names a configured target or endpoint.
                        forbidden_properties.remove("url")
                    self.assertTrue(properties.isdisjoint(forbidden_properties))
                    spec = ACTION_CATALOG.get(tool.name)
                    self.assertEqual(
                        spec.risk == RiskClass.READ,
                        tool.annotations.read_only_hint,
                    )
                tools_by_name = {tool.name: tool for tool in listed.tools}
                voice_catalog_schema = tools_by_name["pandrator_get_voice_catalog"].input_schema
                voice_properties = voice_catalog_schema["properties"]
                self.assertEqual(
                    ["", "childlike", "youthful", "adult", "older"],
                    voice_properties["perceived_age"]["enum"],
                )
                self.assertEqual("", voice_properties["perceived_age"]["default"])
                for field in ("delivery_preset", "tag"):
                    self.assertEqual(40, voice_properties[field]["maxLength"])
                    self.assertEqual("", voice_properties[field]["default"])
                self.assertEqual(1024, voice_properties["cursor"]["anyOf"][0]["maxLength"])
                self.assertEqual(1, voice_properties["limit"]["minimum"])
                self.assertEqual(200, voice_properties["limit"]["maximum"])

                response_mode_tools = (
                    "pandrator_get_tts_catalog",
                    "pandrator_get_voice_catalog",
                    "pandrator_assemble_generation_run",
                    "pandrator_list_generation_runs",
                    "pandrator_list_generation_segments",
                    "pandrator_list_work",
                    "pandrator_get_work",
                    "pandrator_get_work_log",
                    "pandrator_regenerate_segments",
                    "pandrator_revise_speech_block_plan",
                    "pandrator_select_take",
                    "pandrator_update_generation_segment",
                )
                for tool_name in response_mode_tools:
                    mode_schema = tools_by_name[tool_name].input_schema["properties"][
                        "response_mode"
                    ]
                    self.assertEqual(["standard", "structured"], mode_schema["enum"])
                    self.assertEqual("standard", mode_schema["default"])

                design_action = ACTION_CATALOG.get("pandrator_design_google_voice")
                self.assertEqual("DesignGoogleVoiceInput", design_action.input_model)
                self.assertEqual(RiskClass.WRITE, design_action.risk)
                self.assertEqual("app.write", design_action.required_scope)
                self.assertEqual("designGoogleVoice", design_action.downstream_operation_id)
                self.assertEqual("POST", design_action.method)
                self.assertEqual("/api/v1/voices/design/google", design_action.path)
                self.assertTrue(design_action.requires_idempotency)
                self.assertFalse(
                    tools_by_name["pandrator_trash_session"].annotations.destructive_hint
                )
                self.assertFalse(
                    tools_by_name["pandrator_restore_session"].annotations.destructive_hint
                )
                self.assertTrue(
                    tools_by_name["pandrator_delete_output"].annotations.destructive_hint
                )
                self.assertTrue(
                    tools_by_name[
                        "pandrator_delete_session_permanently"
                    ].annotations.destructive_hint
                )
                self.assertTrue(
                    tools_by_name["pandrator_delete_session_permanently"].input_schema[
                        "properties"
                    ]["confirm"]["const"]
                )
                self.assertIn(
                    "confirm",
                    tools_by_name["pandrator_delete_session_permanently"].input_schema["required"],
                )
                voice_setup_schema = tools_by_name["pandrator_configure_voice_setup"].input_schema
                self.assertEqual(
                    ["single_voice", "multi_voice"],
                    voice_setup_schema["properties"]["mode"]["enum"],
                )
                self.assertEqual(
                    64,
                    voice_setup_schema["properties"]["expected_revision"]["maxLength"],
                )
                self.assertFalse(
                    tools_by_name["pandrator_delete_output"].annotations.idempotent_hint
                )
                self.assertIn(
                    "include_trashed",
                    tools_by_name["pandrator_list_sessions"].input_schema["properties"],
                )
                for source_tool in (
                    "pandrator_create_text_source",
                    "pandrator_import_local_source",
                    "pandrator_attach_existing_source",
                ):
                    self.assertEqual(
                        ["primary", "reference", "transcript", "media"],
                        tools_by_name[source_tool].input_schema["properties"]["role"]["enum"],
                    )
                self.assertIn(
                    "edit_media",
                    tools_by_name["pandrator_create_session"].input_schema["properties"][
                        "included_stages"
                    ]["items"]["enum"],
                )
                update_stages_schema = tools_by_name["pandrator_update_session"].input_schema[
                    "properties"
                ]["included_stages"]
                update_stages_array = next(
                    item for item in update_stages_schema["anyOf"] if item.get("type") == "array"
                )
                self.assertIn("edit_media", update_stages_array["items"]["enum"])
                media_edit_schema = tools_by_name["pandrator_plan_media_edit_workflow"].input_schema
                self.assertTrue(
                    tools_by_name["pandrator_plan_media_edit_workflow"].annotations.read_only_hint
                )
                self.assertIn("recording_source", media_edit_schema["properties"])
                self.assertIn("transcript_source", media_edit_schema["properties"])
                self.assertEqual(
                    ["ctc", "ctc_asr_fallback", "asr"],
                    media_edit_schema["properties"]["caption_alignment_method"]["enum"],
                )
                self.assertEqual(
                    [
                        "auto",
                        "canary-ctc-aligner",
                        "canary-ctc-aligner-q4_k.gguf",
                        "qwen3-forced-aligner",
                    ],
                    media_edit_schema["properties"]["caption_alignment_ctc_model"]["enum"],
                )
                topology_schema = tools_by_name["pandrator_revise_speech_block_plan"].input_schema
                topology_validator = Draft202012Validator(topology_schema)
                self.assertEqual(
                    r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,199}$",
                    topology_schema["properties"]["idempotency_key"]["pattern"],
                )
                self.assertTrue(
                    list(
                        topology_validator.iter_errors(
                            {
                                "session_id": "session-1",
                                "expected_revision_id": "revision-1",
                                "action": "restore",
                                "target_revision_id": "revision-0",
                                "idempotency_key": "!!!!!!!!",
                            }
                        )
                    )
                )
                execution_contracts = {
                    "pandrator_create_dispatch_run": {
                        "session_id": "session-1",
                        "kind": "correction",
                        "idempotency_key": "dispatch-key",
                    },
                    "pandrator_create_speech_optimization_dispatch_run": {
                        "session_id": "session-1",
                        "idempotency_key": "speech-key",
                    },
                    "pandrator_plan_orchestrated_workflow": {
                        "session_id": "session-1",
                        "goal": "Create the final export",
                    },
                }
                for name, base in execution_contracts.items():
                    schema = tools_by_name[name].input_schema
                    validator = Draft202012Validator(schema)
                    self.assertIn("context_capsule", schema["properties"])
                    execution_mode_schema = schema["properties"]["execution_mode"]
                    self.assertEqual("string", execution_mode_schema["type"])
                    self.assertEqual(["serial", "parallel"], execution_mode_schema["enum"])
                    max_parallel_schema = schema["properties"]["max_parallel_batches"]
                    self.assertEqual("integer", max_parallel_schema["type"])
                    self.assertEqual(1, max_parallel_schema["minimum"])
                    self.assertEqual(8, max_parallel_schema["maximum"])
                    policy_description = (
                        "Serial requires max_parallel_batches=1; parallel requires 2 through 8."
                    )
                    self.assertEqual(policy_description, execution_mode_schema["description"])
                    self.assertEqual(policy_description, max_parallel_schema["description"])
                    self.assertFalse(list(validator.iter_errors(base)))
                    self.assertFalse(
                        list(
                            validator.iter_errors(
                                {
                                    **base,
                                    "execution_mode": "parallel",
                                    "max_parallel_batches": 3,
                                }
                            )
                        )
                    )
                    # The published signature stays flat; input validation
                    # enforces the cross-field policy at invocation time.
                    for execution_mode, max_parallel_batches, expected_message in (
                        (
                            "serial",
                            2,
                            "Value error, Serial execution requires max_parallel_batches=1.",
                        ),
                        (
                            "parallel",
                            1,
                            "Value error, Parallel execution requires "
                            "max_parallel_batches from 2 to 8.",
                        ),
                    ):
                        invalid_execution = await client.call_tool(
                            name,
                            {
                                **base,
                                "execution_mode": execution_mode,
                                "max_parallel_batches": max_parallel_batches,
                            },
                        )
                        self.assertTrue(invalid_execution.is_error)
                        failure_text = invalid_execution.content[0].text
                        failure = json.loads(failure_text[failure_text.index("{") :])
                        self.assertEqual("validation_error", failure["code"])
                        self.assertTrue(failure["request_id"])
                        self.assertEqual(
                            expected_message,
                            failure["details"]["errors"][0]["msg"],
                        )
                dispatch_tools = {
                    tool.name: tool for tool in listed.tools if "dispatch" in tool.name
                }
                self.assertEqual(
                    {
                        "pandrator_claim_dispatch_batch",
                        "pandrator_claim_media_edit_dispatch_batch",
                        "pandrator_claim_source_cleaning_dispatch_batch",
                        "pandrator_claim_speech_optimization_dispatch_batch",
                        "pandrator_create_dispatch_run",
                        "pandrator_create_media_edit_dispatch_run",
                        "pandrator_create_source_cleaning_dispatch_run",
                        "pandrator_create_speech_optimization_dispatch_run",
                        "pandrator_get_dispatch_run",
                        "pandrator_get_dispatch_preview",
                        "pandrator_get_media_edit_dispatch_run",
                        "pandrator_get_source_cleaning_dispatch_run",
                        "pandrator_get_speech_optimization_dispatch_run",
                        "pandrator_inspect_source_cleaning_dispatch_extraction",
                        "pandrator_inspect_dispatch_split_boundaries",
                        "pandrator_list_dispatch_runs",
                        "pandrator_list_media_edit_dispatch_runs",
                        "pandrator_list_source_cleaning_dispatch_runs",
                        "pandrator_list_speech_optimization_dispatch_runs",
                        "pandrator_release_dispatch_batch",
                        "pandrator_release_media_edit_dispatch_batch",
                        "pandrator_release_source_cleaning_dispatch_batch",
                        "pandrator_release_speech_optimization_dispatch_batch",
                        "pandrator_renew_dispatch_batch",
                        "pandrator_renew_media_edit_dispatch_batch",
                        "pandrator_renew_source_cleaning_dispatch_batch",
                        "pandrator_renew_speech_optimization_dispatch_batch",
                        "pandrator_terminate_dispatch_run",
                        "pandrator_terminate_media_edit_dispatch_run",
                        "pandrator_terminate_source_cleaning_dispatch_run",
                        "pandrator_terminate_speech_optimization_dispatch_run",
                        "pandrator_submit_dispatch_batch",
                        "pandrator_submit_media_edit_dispatch_batch",
                        "pandrator_submit_source_cleaning_dispatch_batch",
                        "pandrator_submit_speech_optimization_dispatch_batch",
                    },
                    set(dispatch_tools),
                )
                for name in (
                    "pandrator_inspect_dispatch_split_boundaries",
                    "pandrator_list_dispatch_runs",
                    "pandrator_get_dispatch_run",
                    "pandrator_get_dispatch_preview",
                    "pandrator_get_media_edit_dispatch_run",
                    "pandrator_list_source_cleaning_dispatch_runs",
                    "pandrator_get_source_cleaning_dispatch_run",
                    "pandrator_list_speech_optimization_dispatch_runs",
                    "pandrator_get_speech_optimization_dispatch_run",
                    "pandrator_list_media_edit_dispatch_runs",
                ):
                    self.assertTrue(dispatch_tools[name].annotations.read_only_hint)
                for name in set(dispatch_tools) - {
                    "pandrator_inspect_dispatch_split_boundaries",
                    "pandrator_list_dispatch_runs",
                    "pandrator_get_dispatch_run",
                    "pandrator_get_dispatch_preview",
                    "pandrator_list_source_cleaning_dispatch_runs",
                    "pandrator_get_source_cleaning_dispatch_run",
                    "pandrator_list_speech_optimization_dispatch_runs",
                    "pandrator_get_speech_optimization_dispatch_run",
                    "pandrator_list_media_edit_dispatch_runs",
                    "pandrator_get_media_edit_dispatch_run",
                }:
                    self.assertFalse(dispatch_tools[name].annotations.read_only_hint)
                for name in (
                    "pandrator_renew_dispatch_batch",
                    "pandrator_release_dispatch_batch",
                    "pandrator_submit_dispatch_batch",
                    "pandrator_renew_source_cleaning_dispatch_batch",
                    "pandrator_release_source_cleaning_dispatch_batch",
                    "pandrator_submit_source_cleaning_dispatch_batch",
                    "pandrator_renew_speech_optimization_dispatch_batch",
                    "pandrator_release_speech_optimization_dispatch_batch",
                    "pandrator_submit_speech_optimization_dispatch_batch",
                    "pandrator_renew_media_edit_dispatch_batch",
                    "pandrator_release_media_edit_dispatch_batch",
                    "pandrator_submit_media_edit_dispatch_batch",
                    "pandrator_inspect_source_cleaning_dispatch_extraction",
                ):
                    self.assertIn(
                        "lease_token",
                        dispatch_tools[name].input_schema["properties"],
                    )
                    self.assertNotIn(
                        "token",
                        dispatch_tools[name].input_schema["properties"],
                    )
                workspace_create_tool = next(
                    tool for tool in listed.tools if tool.name == "pandrator_create_workspace"
                )
                assert workspace_create_tool.meta is not None
                self.assertEqual(
                    ["app.read", "app.write", "app.workspaces.enroll"],
                    workspace_create_tool.meta["pandrator/requiredScopes"],
                )
                explain_schema = next(
                    tool.input_schema
                    for tool in listed.tools
                    if tool.name == "pandrator_explain_system"
                )
                self.assertEqual(
                    [
                        "artifacts-and-revisions",
                        "audiobooks",
                        "collaboration",
                        "durable-work",
                        "generation-controls",
                        "manager-and-recovery",
                        "multivoice-audiobooks",
                        "overview",
                        "providers-and-voices",
                        "remote-targets",
                        "security-boundaries",
                        "subtitles",
                        "voiceover-and-dubbing",
                        "voice-casting",
                        "workflows",
                    ],
                    explain_schema["properties"]["topic"]["enum"],
                )

                result = await client.call_tool(
                    "pandrator_explain_system",
                    {
                        "topic": "overview",
                        "include_live_context": False,
                    },
                )
                self.assertFalse(result.is_error)
                self.assertEqual(
                    result.structured_content,
                    json.loads(result.content[0].text),
                )
                self.assertEqual(
                    "overview",
                    result.structured_content["result"]["topic"],
                )
                alias_result = await client.call_tool(
                    "pandrator_explain_system",
                    {
                        "topic": "durable workflows",
                        "include_live_context": False,
                    },
                )
                self.assertFalse(alias_result.is_error)
                self.assertEqual(
                    "durable-work",
                    alias_result.structured_content["result"]["topic"],
                )
                failed = await client.call_tool(
                    "pandrator_list_sessions",
                    {},
                )
                self.assertTrue(failed.is_error)
                failure_text = failed.content[0].text
                failure = json.loads(failure_text[failure_text.index("{") :])
                self.assertIn(
                    failure["code"],
                    {"application_unavailable", "network_policy_denied"},
                )
                self.assertTrue(failure["request_id"])

                invalid_topology = await client.call_tool(
                    "pandrator_revise_speech_block_plan",
                    {
                        "session_id": "session-1",
                        "expected_revision_id": "revision-1",
                        "action": "restore",
                        "segment_id": "segment-1",
                        "idempotency_key": "topology:invalid:1",
                    },
                )
                self.assertTrue(invalid_topology.is_error)
                failure_text = invalid_topology.content[0].text
                failure = json.loads(failure_text[failure_text.index("{") :])
                self.assertEqual("validation_error", failure["code"])
                self.assertTrue(failure["request_id"])
                self.assertTrue(failure["details"]["errors"])

                resources = await client.list_resources()
                self.assertIn(
                    "pandrator://guide/index",
                    {str(resource.uri) for resource in resources.resources},
                )
                templates = await client.list_resource_templates()
                template_uris = {template.uri_template for template in templates.resource_templates}
                self.assertIn("pandrator://guide/{topic}", template_uris)
                self.assertIn(
                    "pandrator://sessions/{session_id}/workflow",
                    template_uris,
                )

                prompts = await client.list_prompts()
                self.assertEqual(
                    [
                        "diagnose_failed_work",
                        "dub_media",
                        "produce_subtitles",
                        "produce_voiceover_end_to_end",
                        "repair_pandrator_instance",
                        "run_passive_processing",
                        "start_audiobook",
                    ],
                    sorted(prompt.name for prompt in prompts.prompts),
                )
                prompt = await client.get_prompt(
                    "produce_voiceover_end_to_end",
                    {"goal": "Create translated course deliverables."},
                )
                prompt_text = "\n".join(
                    item.content.text for item in prompt.messages if hasattr(item.content, "text")
                )
                self.assertIn("pandrator_browse_local_sources", prompt_text)
                self.assertIn("pandrator_get_tts_catalog", prompt_text)
                self.assertIn("download", prompt_text.casefold())

    async def test_generation_tool_schemas_match_runtime_model_bounds(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = build_runtime(
                McpSettings(
                    target_name="unconfigured",
                    configuration_path=Path(directory) / "missing-targets.json",
                )
            )
            server = build_server(runtime)
            async with Client(server, mode="auto", raise_exceptions=True) as client:
                listed = await client.list_tools()

            tools_by_name = {tool.name: tool for tool in listed.tools}
            model_fields = {
                "pandrator_list_generation_runs": (
                    ListGenerationRunsInput,
                    ("session_id", "limit"),
                ),
                "pandrator_list_generation_segments": (
                    ListGenerationSegmentsInput,
                    ("session_id", "cursor", "limit", "generation_run_id"),
                ),
                "pandrator_revise_speech_block_plan": (
                    ReviseSpeechBlockPlanInput,
                    (
                        "session_id",
                        "expected_revision_id",
                        "idempotency_key",
                        "segment_id",
                        "cursor",
                        "left_segment_id",
                        "right_segment_id",
                        "target_revision_id",
                    ),
                ),
                "pandrator_update_generation_segment": (
                    UpdateGenerationSegmentInput,
                    (
                        "session_id",
                        "segment_id",
                        "expected_revision",
                        "idempotency_key",
                        "optimized_text",
                        "voice_id",
                        "voice",
                        "language",
                    ),
                ),
                "pandrator_get_generation_controls": (
                    GetGenerationControlsInput,
                    ("session_id",),
                ),
                "pandrator_update_generation_controls": (
                    UpdateGenerationControlsInput,
                    (
                        "session_id",
                        "expected_revision",
                        "characters",
                        "cast",
                        "unlock_ids",
                        "idempotency_key",
                    ),
                ),
                "pandrator_update_voice_metadata": (
                    UpdateVoiceMetadataInput,
                    ("voice_id", "expected_revision", "changes"),
                ),
                "pandrator_select_take": (
                    SelectTakeInput,
                    ("segment_id", "take_id", "expected_revision", "idempotency_key"),
                ),
                "pandrator_regenerate_segments": (
                    RegenerateSegmentsInput,
                    ("session_id", "segment_ids", "idempotency_key"),
                ),
                "pandrator_assemble_generation_run": (
                    AssembleGenerationRunInput,
                    ("session_id", "idempotency_key", "generation_run_id"),
                ),
            }

            def typed_branch(property_schema, type_name):
                if property_schema.get("type") == type_name:
                    return property_schema
                return next(
                    branch for branch in property_schema["anyOf"] if branch.get("type") == type_name
                )

            for tool_name, (model, fields) in model_fields.items():
                advertised = tools_by_name[tool_name].input_schema
                model_schema = model.model_json_schema()
                expected_properties = set(model_schema["properties"])
                if tool_name in {
                    "pandrator_assemble_generation_run",
                    "pandrator_list_generation_runs",
                    "pandrator_list_generation_segments",
                    "pandrator_regenerate_segments",
                    "pandrator_revise_speech_block_plan",
                    "pandrator_select_take",
                    "pandrator_update_generation_segment",
                }:
                    expected_properties.add("response_mode")
                self.assertEqual(
                    expected_properties,
                    set(advertised["properties"]),
                    tool_name,
                )
                if tool_name in {
                    "pandrator_assemble_generation_run",
                    "pandrator_list_generation_runs",
                    "pandrator_list_generation_segments",
                    "pandrator_regenerate_segments",
                    "pandrator_revise_speech_block_plan",
                    "pandrator_select_take",
                    "pandrator_update_generation_segment",
                }:
                    response_mode_schema = advertised["properties"]["response_mode"]
                    self.assertEqual(["standard", "structured"], response_mode_schema["enum"])
                    self.assertEqual("standard", response_mode_schema["default"])
                for field_name in fields:
                    expected = model_schema["properties"][field_name]
                    type_name = expected.get("type")
                    if type_name is None:
                        if "anyOf" not in expected:
                            # A required nested portable model is advertised
                            # directly as a JSON-schema reference.
                            continue
                        branch = next(
                            branch for branch in expected["anyOf"] if branch.get("type") != "null"
                        )
                        type_name = branch.get("type")
                        if type_name is None:
                            # Nested portable models are represented by a $ref;
                            # property-set equality above covers their presence.
                            continue
                    expected = typed_branch(expected, type_name)
                    actual = typed_branch(advertised["properties"][field_name], type_name)
                    for keyword in (
                        "minLength",
                        "maxLength",
                        "minItems",
                        "maxItems",
                        "minimum",
                        "maximum",
                    ):
                        self.assertEqual(
                            expected.get(keyword),
                            actual.get(keyword),
                            f"{tool_name}.{field_name}.{keyword}",
                        )

    async def test_maintained_legacy_protocol_mode_negotiates(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = build_runtime(
                McpSettings(
                    target_name="unconfigured",
                    configuration_path=Path(directory) / "missing-targets.json",
                )
            )
            async with Client(
                build_server(runtime),
                mode="legacy",
                raise_exceptions=True,
            ) as client:
                listed = await client.list_tools()
                self.assertIn(
                    "pandrator_explain_system",
                    {tool.name for tool in listed.tools},
                )

    async def test_stdio_framing_survives_handler_prints_and_warnings(self):
        script = (
            "import warnings\n"
            "import pandrator_mcp.server as adapter\n"
            "from pathlib import Path\n"
            "from pandrator_mcp.context import build_runtime\n"
            "from pandrator_mcp.settings import McpSettings\n"
            "original = adapter.explain_system\n"
            "def noisy(*args):\n"
            "    print('deliberate dependency stdout noise')\n"
            "    warnings.warn('deliberate dependency warning')\n"
            "    return original(*args)\n"
            "adapter.explain_system = noisy\n"
            "runtime = build_runtime(McpSettings("
            "target_name='missing', configuration_path=Path('missing.json')))\n"
            "original_index = runtime.guides.index\n"
            "def noisy_index():\n"
            "    print('deliberate resource stdout noise')\n"
            "    warnings.warn('deliberate resource warning')\n"
            "    return original_index()\n"
            "runtime.guides.index = noisy_index\n"
            "adapter.build_server(runtime).run()\n"
        )
        with tempfile.NamedTemporaryFile(mode="w+", encoding="utf-8") as errors:
            parameters = StdioServerParameters(
                command=sys.executable,
                args=["-c", script],
                cwd=str(Path(__file__).resolve().parents[1]),
                env={"PYTHONWARNINGS": "default"},
            )
            async with (
                stdio_client(parameters, errlog=errors) as streams,
                ClientSession(*streams) as session,
            ):
                await session.initialize()
                result = await session.call_tool(
                    "pandrator_explain_system",
                    {
                        "topic": "overview",
                        "include_live_context": False,
                    },
                )
                self.assertFalse(result.is_error)
                resource = await session.read_resource("pandrator://guide/index")
                self.assertTrue(resource.contents)
            errors.seek(0)
            diagnostics = errors.read()
            self.assertIn("deliberate dependency stdout noise", diagnostics)
            self.assertIn("deliberate dependency warning", diagnostics)
            self.assertIn("deliberate resource stdout noise", diagnostics)
            self.assertIn("deliberate resource warning", diagnostics)

    async def test_modern_protocol_discovery_over_real_stdio(self):
        script = (
            "from pathlib import Path\n"
            "from pandrator_mcp.context import build_runtime\n"
            "from pandrator_mcp.server import build_server\n"
            "from pandrator_mcp.settings import McpSettings\n"
            "runtime = build_runtime(McpSettings("
            "target_name='missing', configuration_path=Path('missing.json')))\n"
            "build_server(runtime).run()\n"
        )
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-c", script],
            cwd=str(Path(__file__).resolve().parents[1]),
        )
        async with Client(parameters, mode="auto", raise_exceptions=True) as client:
            self.assertEqual("2026-07-28", client.protocol_version)
            self.assertEqual(__version__, client.server_info.version)
            listed = await client.list_tools()
            self.assertIn(
                "pandrator_create_dispatch_run",
                {tool.name for tool in listed.tools},
            )
            by_name = {tool.name: tool for tool in listed.tools}
            topology_schema = by_name["pandrator_revise_speech_block_plan"].input_schema
            self.assertIn("resegment", topology_schema["properties"]["action"]["enum"])
            self.assertIn("boundaries", topology_schema["properties"])
            catalogue_schema = by_name["pandrator_get_audio_cpp_catalogue"].input_schema
            self.assertEqual(
                {
                    "category",
                    "family",
                    "query",
                    "language",
                    "capability",
                    "commercial_use",
                    "recommended_only",
                    "limit",
                    "offset",
                    "detail",
                },
                set(catalogue_schema["properties"]),
            )
            self.assertEqual(160, catalogue_schema["properties"]["query"]["maxLength"])
            self.assertEqual(
                ["", "permitted", "noncommercial", "conditional", "unknown"],
                catalogue_schema["properties"]["commercial_use"]["enum"],
            )
            self.assertEqual(
                "boolean",
                catalogue_schema["properties"]["recommended_only"]["type"],
            )
            self.assertEqual(1, catalogue_schema["properties"]["limit"]["minimum"])
            self.assertEqual(100, catalogue_schema["properties"]["limit"]["maximum"])
            self.assertEqual(0, catalogue_schema["properties"]["offset"]["minimum"])
            self.assertEqual(10_000, catalogue_schema["properties"]["offset"]["maximum"])
            model_schema = by_name["pandrator_plan_component_change"].input_schema
            Draft202012Validator(model_schema).validate(
                {
                    "kind": "install",
                    "expected_revision": 0,
                    "idempotency_key": "model-add-test",
                    "components": [
                        {
                            "component_id": "audio_cpp",
                            "options": {
                                "add_models": ["fish_audio_s2_pro_q8_0"],
                            },
                        }
                    ],
                }
            )


if __name__ == "__main__":
    unittest.main()
