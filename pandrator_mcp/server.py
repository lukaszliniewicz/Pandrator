"""July 2026 MCP adapter for Pandrator guidance and bounded automation."""

from __future__ import annotations

import json
import logging
import re
import sys
import uuid
from collections.abc import Callable
from contextlib import suppress
from typing import Annotated, Any, Literal

from pydantic import Field, TypeAdapter, ValidationError, WithJsonSchema

from . import __version__
from .argument_validation import create_argument_validation_extension
from .catalog import ACTION_CATALOG, ActionSpec
from .context import McpRuntime
from .errors import FailureCode, NextAction, PandratorMcpError, ToolFailure
from .native_enums import NativeNullableEnum
from .registrations.dispatch import (
    register_dispatch_batch_tools,
    register_dispatch_lifecycle_tools,
    register_dispatch_run_tools,
)
from .registrations.generation import (
    register_generation_execution_tools,
    register_generation_plan_tools,
)
from .registrations.media_edit import (
    register_media_edit_dispatch_tools,
    register_media_edit_tools,
)
from .registrations.prompts import register_prompts
from .registrations.resources import register_resources
from .registrations.session_settings import (
    register_session_settings_read_tools,
    register_session_settings_write_tools,
)
from .registrations.sessions import (
    register_session_library_tools,
    register_session_setup_tools,
)
from .registrations.source_cleaning_dispatch import register_source_cleaning_dispatch_tools
from .registrations.source_left_out import register_source_left_out_tools
from .registrations.speech_optimization_dispatch import register_speech_optimization_dispatch_tools
from .registrations.subtitle_passages import register_subtitle_passage_tools
from .registrations.transcription import register_transcription_tools
from .request_context import begin_request, end_request
from .results import ToolOutcome
from .schemas import (
    AdoptSubtitleSourceInput,
    BrowseLocalSourcesInput,
    CancelWorkInput,
    CapabilitiesInput,
    ConfigureTtsInput,
    ControlRuntimeInput,
    CreateTextSourceInput,
    CuePatchInput,
    DeleteOutputInput,
    DescribeParametersInput,
    DownloadArtifactInput,
    ElevenLabsVoiceSettingsInput,
    ExecuteComponentPlanInput,
    ExecuteWorkflowPlanInput,
    ExplainSystemInput,
    GetSubtitleEvidenceInput,
    GetWorkflowInput,
    GetWorkInput,
    GetWorkLogInput,
    GuideTopic,
    ImportLocalSourceInput,
    ImportSourceUrlInput,
    ImportSubtitlesInput,
    ListArtifactsInput,
    ListSourcesInput,
    ListWorkInput,
    ManagerDesiredComponentInput,
    ManagerStatusInput,
    PatchSubtitleCuesInput,
    PlanComponentChangeInput,
    PlanExportVariantInput,
    PlanOrchestratedWorkflowInput,
    PlanWorkflowInput,
    PreviewSubtitlesInput,
    ProviderStatusInput,
    RecommendNextStepsInput,
    ReplaceSubtitleTextInput,
    RequestSubtitleEvidenceInput,
    ResolveSubtitleEvidenceInput,
    SubtitleStage,
    SystemStatusInput,
    TargetStatusInput,
    TtsCatalogInput,
    VoiceCatalogInput,
)
from .schemas.common import IdempotencyKey
from .schemas.delegation import (
    DelegationContextCapsuleInput,
    native_execution_policy_json_schema,
)
from .schemas.e2e import AudioCppCatalogueInput, TtsCatalogRefreshInput
from .schemas.inventory import MAX_ARTIFACT_LIST_OFFSET
from .schemas.subtitle_evidence import EvidenceRoute, GetSubtitleEvidenceRoutesInput
from .schemas.voice_lifecycle import VoiceCatalogField
from .schemas.workflow_inputs import (
    ConfigureSpeechOptimizationInput,
    GetWorkflowInputsInput,
    SelectWorkflowInputInput,
)
from .tools import (
    adopt_subtitle_source,
    browse_local_sources,
    cancel_work,
    capabilities,
    configure_tts,
    control_runtime,
    create_text_source,
    delete_output,
    describe_parameters,
    download_artifact,
    execute_component_plan,
    execute_workflow_plan,
    explain_system,
    get_subtitle_evidence,
    get_work,
    get_work_log,
    get_workflow,
    import_local_source,
    import_source_url,
    import_subtitles,
    list_artifacts,
    list_sources,
    list_work,
    manager_doctor,
    manager_status,
    patch_subtitle_cues,
    plan_component_change,
    plan_export_variant,
    plan_orchestrated_workflow,
    plan_workflow,
    preview_subtitles,
    provider_status,
    recommend_next_steps,
    replace_subtitle_text,
    request_subtitle_evidence,
    resolve_subtitle_evidence,
    system_status,
    target_status,
    tts_catalog,
    voice_catalog,
)
from .tools.e2e import audio_cpp_catalogue, refresh_tts_catalog
from .tools.subtitle_evidence import get_subtitle_evidence_routes
from .tools.workflow_inputs import (
    configure_speech_optimization,
    get_workflow_inputs,
    select_workflow_input,
)
from .toolsets import offered, set_of, sets_not_loaded
from .waits import WAIT_DESCRIPTION

_CUE_PATCHES_SCHEMA = Annotated[
    list[dict[str, Any]],
    WithJsonSchema(
        {
            "type": "array",
            "items": CuePatchInput.model_json_schema(),
        }
    ),
]


logger = logging.getLogger(__name__)


def _tool_failure(error: PandratorMcpError, request_id: str) -> Exception:
    failure = ToolFailure(
        code=TypeAdapter(FailureCode).validate_python(error.code),
        message=str(error),
        request_id=request_id,
        details=error.details,
        retryable=error.retryable,
        next_actions=error.next_actions,
    )
    # Import lazily so ordinary CLI/configuration operations remain usable
    # without importing the protocol runtime. ToolError is the SDK's expected
    # business-failure channel and becomes a normal tool result with isError.
    from mcp.server.mcpserver.exceptions import ToolError

    return ToolError(failure.model_dump_json())


def _guarded_call(function, *args, refuse_values: bool = True) -> tuple[str, Any]:
    request_id = str(uuid.uuid4())
    tokens = begin_request(request_id)
    try:
        result = function(*args)
    except PandratorMcpError as error:
        raise _tool_failure(error, request_id) from error
    except (ValueError, re.error) as error:
        # A resource takes no values beyond its address: what fails inside its
        # handler is not the caller's to correct.
        if not refuse_values:
            raise
        if isinstance(error, ValidationError):
            raise _tool_failure(_invalid_input(error), request_id) from error
        logger.exception("A tool refused its values (request %s).", request_id)
        raise _tool_failure(
            PandratorMcpError(
                "validation_error",
                "The request could not be made with these values. The MCP server's "
                "log says why, under this request ID.",
            ),
            request_id,
        ) from error
    finally:
        # While it serves, the stdio transport sends descriptor 1 to stderr. What a
        # library printed goes there now, not onto the wire once serving has ended.
        # A server without a console may have no standard output at all.
        with suppress(AttributeError, OSError, ValueError):
            sys.stdout.flush()
        end_request(tokens)
    return request_id, result


def _recommendation_outcome(runtime: McpRuntime, arguments: RecommendNextStepsInput) -> ToolOutcome:
    """The recommendation, with its one next step where every answer has it."""

    result = recommend_next_steps(runtime, arguments)
    step = result.get("next_action") if isinstance(result, dict) else None
    return ToolOutcome(result=result, next_actions=[NextAction(**step)] if step else [])


def _call(function, *args) -> dict[str, Any]:
    request_id, result = _guarded_call(function, *args)
    if isinstance(result, ToolOutcome):
        return {
            "schema_version": "1",
            "request_id": request_id,
            "result": result.result,
            "work": (result.work.model_dump(mode="json") if result.work is not None else None),
            "warnings": [warning.model_dump(mode="json") for warning in result.warnings],
            "next_actions": [action.model_dump(mode="json") for action in result.next_actions],
        }
    return {
        "schema_version": "1",
        "request_id": request_id,
        "result": result,
        "work": None,
        "warnings": [],
        "next_actions": [],
    }


def _response(envelope: dict[str, Any], mode: str = "standard") -> Any:
    """Opt-in structured transport: full data once, compact text fallback.

    Standard mode retains the SDK's full text serialization for older clients.
    Clients selecting structured mode must consume structuredContent.
    """
    if mode == "standard":
        return envelope
    from mcp.types import CallToolResult, TextContent

    result = envelope.get("result") or {}
    summary = {
        "schema_version": envelope["schema_version"],
        "request_id": envelope["request_id"],
        "data": "structuredContent",
        **{
            key: result[key]
            for key in ("run_id", "batch_id", "status", "manifest_hash")
            if isinstance(result, dict) and key in result
        },
    }
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(summary, separators=(",", ":")))],
        structured_content=envelope,
    )


def _input_from_factory(factory: Callable[[], Any]) -> Any:
    try:
        return factory()
    except ValidationError as error:
        raise _invalid_input(error) from error


def _invalid_input(error: ValidationError) -> PandratorMcpError:
    return PandratorMcpError(
        "validation_error",
        "The tool input is invalid.",
        details={
            "errors": error.errors(
                include_url=False,
                include_context=False,
                include_input=False,
            )
        },
    )


def _call_with_input_factory(
    function,
    runtime: McpRuntime,
    factory: Callable[[], Any],
) -> dict[str, Any]:
    """Construct tool arguments inside the request and stdout guard."""

    def invoke() -> Any:
        arguments = _input_from_factory(factory)
        return function(runtime, arguments)

    return _call(invoke)


def _call_with_validated_input(
    function,
    runtime: McpRuntime,
    model: type[Any],
    values: dict[str, Any],
) -> dict[str, Any]:
    return _call_with_input_factory(function, runtime, lambda: model.model_validate(values))


def _resource_call(function, *args) -> str:
    from mcp.server.mcpserver.exceptions import ResourceError, ToolError

    try:
        _, result = _guarded_call(function, *args, refuse_values=False)
    except ToolError as error:
        raise ResourceError(str(error)) from error
    if isinstance(result, ToolOutcome):
        result = result.result
    return json.dumps(result, ensure_ascii=False, indent=2)


def _resource_call_with_input_factory(
    function,
    runtime: McpRuntime,
    factory: Callable[[], Any],
) -> str:
    return _resource_call(lambda: function(runtime, _input_from_factory(factory)))


def build_server(
    runtime: McpRuntime, *, toolsets: tuple[str, ...] = (), read_only_tools: bool = False
):
    """Construct a July 2026 MCP server without importing the SDK eagerly.

    ``toolsets`` names the sets to offer, all of them if it is empty (``toolsets.py``).
    """

    try:
        from mcp.server import MCPServer
        from mcp.types import ToolAnnotations
    except ImportError as error:
        raise RuntimeError(
            "pandrator-mcp requires the pinned mcp==2.4.1 runtime dependency."
        ) from error

    def registered_tool_schema(name: str) -> dict[str, Any] | None:
        registered = server._tool_manager.get_tool(name)
        return registered.parameters if registered is not None else None

    def check_tool_arguments(name: str, arguments: dict[str, Any]) -> PandratorMcpError | None:
        registered = server._tool_manager.get_tool(name)
        try:
            if registered is not None:
                registered.fn_metadata.validate_arguments(arguments)
        except ValidationError as error:
            return _invalid_input(error)
        except Exception:
            # Left to the call itself, which reports a crash of a validator.
            return None
        return None

    def is_offered(action: ActionSpec) -> bool:
        return offered(action.name, toolsets) and not (read_only_tools and action.mutating)

    def not_offered(name: str) -> PandratorMcpError | None:
        """Why a tool that Pandrator has is not among those of this connection."""
        action = ACTION_CATALOG.find(name)
        if action is None or is_offered(action):
            return None
        if read_only_tools and action.mutating:
            why = "This connection may only read. Without --read-only the tool can be used."
        else:
            loaded = ",".join((*toolsets, set_of(name) or ""))
            why = (
                f"This tool belongs to the set {set_of(name)!r}, which this connection does not "
                f"load. The person can start pandrator-mcp with --toolsets {loaded}, or without "
                "that option for all tools."
            )
        return PandratorMcpError("tool_not_loaded", why)

    others = sets_not_loaded(toolsets)
    server = MCPServer(
        "Pandrator",
        version=__version__,
        extensions=[
            create_argument_validation_extension(
                registered_tool_schema, check_tool_arguments, _tool_failure, not_offered
            )
        ],
        instructions=(
            "Pandrator makes audiobooks from books and texts, transcribes and translates "
            "subtitles, and dubs videos. Use these tools to import a source, choose a voice, "
            "generate narration, correct a passage and export M4B, MP3, SRT or video. Start "
            "with pandrator_recommend_next_steps, or: pandrator_create_session, "
            "pandrator_import_local_source, pandrator_configure_tts, pandrator_plan_workflow, "
            "pandrator_execute_workflow_plan. Follow running work with pandrator_get_work "
            "(wait_seconds=45), then pandrator_download_artifact.\n\n"
            "Rules: Before you execute a plan, ask the person about each confirmation it "
            "lists (costs, text sent to a provider). Check in the plan which text will be "
            "spoken and in which language, and what will be done again. Use only the "
            "configured target and approved folders. In a shared workspace use the person's "
            "own identity; never share an Owner credential. More: pandrator_explain_system, "
            "topics audiobooks, subtitles, dubbing-voiceover, collaboration."
            + (
                "\n\nThis connection loads only part of the tools. Not loaded: "
                + " ".join(f"{name}: {about}" for name, about in others.items())
                if others
                else ""
            )
            + ("\n\nThis connection may only read." if read_only_tools else "")
        ),
    )
    read_only = ToolAnnotations(read_only_hint=True, open_world_hint=False)
    write_action = ToolAnnotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
    revisioned_write_action = ToolAnnotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=False,
    )
    execute_action = ToolAnnotations(
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=True,
        open_world_hint=False,
    )
    destructive_action = ToolAnnotations(
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=False,
    )

    from .registrations.generation_recast import register_generation_recast_tools
    from .tools.accounts import register_account_tools
    from .tools.audiobook import register_audiobook_tools
    from .tools.comparison_exports import register_comparison_export_tools
    from .tools.generation_controls import register_generation_controls_tools
    from .tools.generation_operations import register_generation_operation_tools
    from .tools.performance import register_performance_tools
    from .tools.project_copy import register_project_copy_tools
    from .tools.project_sharing import register_project_sharing_tools
    from .tools.pronunciations import register_pronunciation_tools
    from .tools.public_links import register_public_link_tools
    from .tools.session_branches import register_session_branch_tools
    from .tools.session_purge import register_session_purge_tools
    from .tools.sounds import register_sound_tools
    from .tools.speech_editor import register_speech_editor_tools
    from .tools.voice_lifecycle import register_voice_lifecycle_tools
    from .tools.voice_metadata import register_voice_metadata_tools
    from .tools.voice_setup import register_voice_setup_tools
    from .tools.workspaces import register_workspace_tools

    register_generation_operation_tools(
        server, runtime, _call_with_validated_input, _response, read_only=read_only
    )
    register_workspace_tools(
        server,
        runtime,
        _call_with_validated_input,
        _response,
        read_only=read_only,
        write_action=write_action,
    )
    register_project_sharing_tools(
        server,
        runtime,
        _call_with_validated_input,
        _response,
        read_only=read_only,
        write_action=write_action,
    )
    register_public_link_tools(
        server,
        runtime,
        _call_with_validated_input,
        _response,
        read_only=read_only,
        write_action=write_action,
    )
    register_project_copy_tools(
        server,
        runtime,
        _call_with_validated_input,
        _response,
        read_only=read_only,
        write_action=write_action,
    )
    register_account_tools(
        server,
        runtime,
        _call_with_validated_input,
        _response,
        read_only=read_only,
        write_action=write_action,
        execute_action=execute_action,
        destructive_action=destructive_action,
    )
    register_pronunciation_tools(
        server,
        runtime,
        _call_with_validated_input,
        _response,
        read_only=read_only,
        revisioned_write_action=revisioned_write_action,
        destructive_action=destructive_action,
    )
    register_performance_tools(
        server,
        runtime,
        _call_with_validated_input,
        _response,
        read_only=read_only,
        write_action=write_action,
    )
    register_speech_editor_tools(
        server,
        runtime,
        _call_with_validated_input,
        _response,
        read_only=read_only,
        write_action=write_action,
    )
    register_comparison_export_tools(
        server, runtime, _call_with_validated_input, _response, execute_action=execute_action
    )
    register_generation_controls_tools(
        server,
        runtime,
        _call_with_validated_input,
        read_only=read_only,
        write_action=write_action,
    )
    register_generation_recast_tools(
        server,
        runtime,
        _call_with_validated_input,
        read_only=read_only,
        write_action=write_action,
    )
    register_audiobook_tools(
        server,
        runtime,
        _call_with_validated_input,
        read_only=read_only,
        write_action=revisioned_write_action,
    )
    register_voice_setup_tools(
        server,
        runtime,
        _call_with_validated_input,
        read_only=read_only,
        write_action=revisioned_write_action,
    )
    register_session_branch_tools(
        server,
        runtime,
        _call_with_validated_input,
        read_only=read_only,
        write_action=revisioned_write_action,
        revisioned_write_action=revisioned_write_action,
    )
    register_session_purge_tools(
        server,
        runtime,
        _call_with_validated_input,
        response=_response,
        read_only=read_only,
        revisioned_write_action=revisioned_write_action,
        destructive_action=destructive_action,
    )
    register_voice_metadata_tools(
        server,
        runtime,
        _call_with_validated_input,
        write_action=revisioned_write_action,
    )
    register_voice_lifecycle_tools(
        server,
        runtime,
        _call_with_validated_input,
        read_only=read_only,
        write_action=write_action,
    )

    register_sound_tools(
        server, runtime, _call_with_validated_input, read_only=read_only, write_action=write_action
    )

    @server.tool(
        name="pandrator_explain_system",
        title="Explain how Pandrator works",
        annotations=read_only,
    )
    def explain_tool(
        topic: GuideTopic = "overview",
        audience: Literal[
            "new_user",
            "operator",
            "developer",
            "administrator",
        ] = "new_user",
        detail: Literal["summary", "full"] = "summary",
        include_live_context: bool = False,
    ) -> dict[str, Any]:
        """Get concise topic guidance; use detail='full' for the complete procedure. Live health/identity lookup is opt-in."""

        return _call_with_input_factory(
            explain_system,
            runtime,
            lambda: ExplainSystemInput(
                topic=topic,
                audience=audience,
                detail=detail,
                include_live_context=include_live_context,
            ),
        )

    @server.tool(
        name="pandrator_recommend_next_steps",
        title="Recommend safe Pandrator next steps",
        annotations=read_only,
    )
    def recommendations_tool(
        session_id: str | None = None,
        goal: str | None = None,
    ) -> dict[str, Any]:
        """Recommend inspect-first steps without changing Pandrator."""

        return _call_with_input_factory(
            _recommendation_outcome,
            runtime,
            lambda: RecommendNextStepsInput(session_id=session_id, goal=goal),
        )

    @server.tool(
        name="pandrator_get_target_status",
        title="Inspect the configured Pandrator target",
        annotations=read_only,
    )
    def target_tool(
        include_authenticated_identity: bool = True,
    ) -> dict[str, Any]:
        """Inspect target reachability and optional pinned identity."""

        return _call_with_input_factory(
            target_status,
            runtime,
            lambda: TargetStatusInput(
                include_authenticated_identity=include_authenticated_identity,
            ),
        )

    @server.tool(
        name="pandrator_get_system_status",
        title="Inspect Pandrator status",
        annotations=read_only,
    )
    def status_tool(
        include_capabilities: bool = True,
        include_manager: bool = True,
    ) -> dict[str, Any]:
        """Inspect application identity, health, capabilities, and Manager state."""

        return _call_with_input_factory(
            system_status,
            runtime,
            lambda: SystemStatusInput(
                include_capabilities=include_capabilities,
                include_manager=include_manager,
            ),
        )

    @server.tool(
        name="pandrator_get_capabilities",
        title="Inspect Pandrator capabilities",
        annotations=read_only,
    )
    def capabilities_tool() -> dict[str, Any]:
        """Inspect side-effect-free runtime and feature capability probes."""

        return _call_with_input_factory(capabilities, runtime, lambda: CapabilitiesInput())

    @server.tool(
        name="pandrator_browse_local_sources",
        title="Browse approved local source roots",
        annotations=read_only,
    )
    def local_sources_browse_tool(
        root_name: Annotated[str | None, Field(max_length=80)] = None,
        directory: Annotated[str, Field(max_length=1024)] = "",
        query: Annotated[str | None, Field(max_length=160)] = None,
        recursive: bool = False,
        sort: Literal["modified_desc", "name_asc"] = "modified_desc",
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
    ) -> dict[str, Any]:
        """List opaque roots or safe relative paths; never expose absolute paths."""

        return _call_with_input_factory(
            browse_local_sources,
            runtime,
            lambda: BrowseLocalSourcesInput(
                root_name=root_name,
                directory=directory,
                query=query,
                recursive=recursive,
                sort=sort,
                limit=limit,
            ),
        )

    register_session_library_tools(
        server,
        runtime,
        _call_with_input_factory,
        read_only=read_only,
        revisioned_write_action=revisioned_write_action,
    )

    @server.tool(
        name="pandrator_get_workflow",
        title="Inspect a Pandrator workflow",
        annotations=read_only,
    )
    def workflow_get_tool(
        session_id: str, response_mode: Literal["standard", "structured"] = "standard"
    ) -> dict[str, Any]:
        """Inspect the stages, prerequisites, and selections for one session."""

        envelope = _call_with_input_factory(
            get_workflow,
            runtime,
            lambda: GetWorkflowInput(session_id=session_id),
        )
        return _response(envelope, response_mode)

    @server.tool(
        name="pandrator_get_workflow_inputs",
        title="Inspect exact workflow inputs",
        annotations=read_only,
    )
    def workflow_inputs_get_tool(session_id: str) -> dict[str, Any]:
        """Read exact consumer inputs, revisions, hashes, and blocking reasons."""
        return _call_with_validated_input(
            get_workflow_inputs, runtime, GetWorkflowInputsInput, {"session_id": session_id}
        )

    @server.tool(
        name="pandrator_select_workflow_input",
        title="Select an exact workflow input",
        annotations=write_action,
    )
    def workflow_input_select_tool(
        session_id: str,
        consumer: Literal["translation", "generation"],
        role: Literal["source", "correction", "translation", "prepared_text", "tts_optimized"],
        artifact_id: str,
        expected_outcome_revision: Annotated[int, Field(ge=0)],
        expected_selection_revision: Annotated[int, Field(ge=0)],
        idempotency_key: IdempotencyKey,
        expected_translation_settings_revision: Annotated[int | None, Field(ge=0)] = None,
        expected_text_settings_revision: Annotated[int | None, Field(ge=0)] = None,
    ) -> dict[str, Any]:
        """Atomically select an input role/version with current manifest revision fences."""
        return _call_with_validated_input(
            select_workflow_input,
            runtime,
            SelectWorkflowInputInput,
            {
                key: value
                for key, value in locals().items()
                if key in SelectWorkflowInputInput.model_fields
            },
        )

    @server.tool(
        name="pandrator_configure_speech_optimization",
        title="Configure speech optimization",
        annotations=write_action,
    )
    def speech_optimization_configure_tool(
        session_id: str,
        mode: Literal["off", "document", "inline"],
        expected_outcome_revision: Annotated[int, Field(ge=0)],
        expected_text_settings_revision: Annotated[int, Field(ge=0)],
        idempotency_key: IdempotencyKey,
        annotation_mode: Literal["off", "dialogue", "speakers"] = "off",
        annotation_only: bool = False,
    ) -> dict[str, Any]:
        """Atomically configure authoritative speech flags and effective text settings."""
        return _call_with_validated_input(
            configure_speech_optimization,
            runtime,
            ConfigureSpeechOptimizationInput,
            {
                key: value
                for key, value in locals().items()
                if key in ConfigureSpeechOptimizationInput.model_fields
            },
        )

    register_dispatch_lifecycle_tools(
        server,
        runtime,
        _call_with_validated_input,
        read_only=read_only,
        write_action=write_action,
    )

    @server.tool(
        name="pandrator_get_subtitle_evidence_routes",
        title="Inspect available audio evidence engines",
        annotations=read_only,
    )
    def subtitle_evidence_routes_tool(
        language: Annotated[str | None, Field(min_length=2, max_length=40)] = None,
        include_languages: bool = False,
        session_id: Annotated[str | None, Field(min_length=1, max_length=80)] = None,
    ) -> dict[str, Any]:
        """Inspect evidence engines; pass session_id for project workspace readiness and authorized audio models.

        Without session_id, collaboration mode returns static engine descriptions.
        Language arrays are opt-in.
        """
        return _call_with_validated_input(
            get_subtitle_evidence_routes,
            runtime,
            GetSubtitleEvidenceRoutesInput,
            {
                "language": language,
                "include_languages": include_languages,
                "session_id": session_id,
            },
        )

    register_media_edit_tools(
        server,
        runtime,
        _call_with_validated_input,
        _response,
        read_only=read_only,
        write_action=write_action,
        execute_action=execute_action,
    )

    register_subtitle_passage_tools(
        server,
        runtime,
        _call_with_validated_input,
        read_only=read_only,
        write_action=write_action,
    )
    register_source_left_out_tools(
        server,
        runtime,
        _call_with_validated_input,
        read_only=read_only,
        write_action=write_action,
    )

    @server.tool(
        name="pandrator_preview_subtitles",
        title="Preview subtitle cues, transcript segments, and translations",
        annotations=read_only,
    )
    def preview_subtitles_tool(
        session_id: str,
        stage: NativeNullableEnum[SubtitleStage] = None,
        artifact_id: str | None = None,
        offset: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=100)] = 20,
        query: str | None = None,
        around_ordinal: Annotated[int | None, Field(ge=1)] = None,
        context: Annotated[int, Field(ge=0, le=20)] = 3,
        start_ordinal: Annotated[int | None, Field(ge=1)] = None,
        end_ordinal: Annotated[int | None, Field(ge=1)] = None,
        response_mode: Literal["standard", "structured"] = "standard",
    ) -> dict[str, Any]:
        """Preview paginated cues and transcript segments inline without downloading."""

        envelope = _call_with_input_factory(
            preview_subtitles,
            runtime,
            lambda: PreviewSubtitlesInput(
                session_id=session_id,
                stage=stage,
                artifact_id=artifact_id,
                offset=offset,
                limit=limit,
                query=query,
                around_ordinal=around_ordinal,
                context=context,
                start_ordinal=start_ordinal,
                end_ordinal=end_ordinal,
            ),
        )
        return _response(envelope, response_mode)

    @server.tool(
        name="pandrator_replace_subtitle_text",
        title="Find and replace text across subtitle cues with revision guard",
        annotations=write_action,
    )
    def replace_subtitle_text_tool(
        session_id: str,
        stage: SubtitleStage,
        expected_revision: Annotated[int, Field(ge=1)],
        search_text: Annotated[str, Field(min_length=1, max_length=500)],
        replacement_text: Annotated[str, Field(max_length=500)],
        idempotency_key: IdempotencyKey,
        match_case: bool = False,
        whole_word: bool = True,
        is_regex: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Find and replace text across subtitle cues with revision guard.

        Unless is_regex is set, both texts are taken as written. whole_word has no
        effect in scripts written without spaces. The answer counts every change,
        shows the first 20 and lists all their ordinals as ranges.
        """

        return _call_with_input_factory(
            replace_subtitle_text,
            runtime,
            lambda: ReplaceSubtitleTextInput(
                session_id=session_id,
                stage=stage,
                expected_revision=expected_revision,
                search_text=search_text,
                replacement_text=replacement_text,
                match_case=match_case,
                whole_word=whole_word,
                is_regex=is_regex,
                dry_run=dry_run,
                idempotency_key=idempotency_key,
            ),
        )

    @server.tool(
        name="pandrator_patch_subtitle_cues",
        title="Patch specific subtitle cues by ordinal with revision guard",
        annotations=write_action,
    )
    def patch_subtitle_cues_tool(
        session_id: str,
        stage: SubtitleStage,
        expected_revision: Annotated[int, Field(ge=1)],
        cues: _CUE_PATCHES_SCHEMA,
        idempotency_key: IdempotencyKey,
    ) -> dict[str, Any]:
        """Patch specific subtitle cues by ordinal while preserving all other cues.

        The answer shows the first 20 changes.
        """

        def make_arguments() -> PatchSubtitleCuesInput:
            parsed_cues = []
            ignored: list[dict[str, Any]] = []
            for item in cues:
                unknown = sorted(set(item) - set(CuePatchInput.model_fields))
                if unknown:
                    ignored.append({"ordinal": item.get("ordinal"), "fields": unknown})
                parsed_cues.append(
                    CuePatchInput.model_validate(
                        {
                            "ordinal": item.get("ordinal"),
                            "text": item.get("text"),
                            "speaker": item.get("speaker"),
                            "start_ms": item.get("start_ms"),
                            "end_ms": item.get("end_ms"),
                        }
                    )
                )
            arguments = PatchSubtitleCuesInput(
                session_id=session_id,
                stage=stage,
                expected_revision=expected_revision,
                cues=parsed_cues,
                idempotency_key=idempotency_key,
            )
            arguments._ignored_cue_fields = ignored
            return arguments

        return _call_with_input_factory(patch_subtitle_cues, runtime, make_arguments)

    @server.tool(
        name="pandrator_import_subtitles",
        title="Import reviewed subtitles from raw SRT text or file",
        annotations=write_action,
    )
    def import_subtitles_tool(
        session_id: str,
        stage: SubtitleStage,
        expected_revision: Annotated[int, Field(ge=0)],
        idempotency_key: IdempotencyKey,
        srt_content: str | None = None,
        filename: str | None = None,
        translation_of_artifact_id: str | None = None,
    ) -> dict[str, Any]:
        """Import reviewed SRT or WebVTT subtitles from text or a file.

        Over an existing document the file replaces it as a new revision: marks,
        review notes and speakers that the file does not give are not carried over,
        and later stages count as out of date. The earlier revision stays.

        Both formats are read for every stage. Every caption is kept exactly as
        the file has it (text, times, line breaks), or the file is refused with
        the number of the caption that cannot be read. For stage translation the
        captions are also linked to the source-language captions named in
        translation_of_artifact_id (default: the current correction, or else
        transcription); the result lists captions that match no source caption
        and source captions left without a translation.
        """

        return _call_with_input_factory(
            import_subtitles,
            runtime,
            lambda: ImportSubtitlesInput(
                session_id=session_id,
                stage=stage,
                expected_revision=expected_revision,
                srt_content=srt_content,
                filename=filename,
                translation_of_artifact_id=translation_of_artifact_id,
                idempotency_key=idempotency_key,
            ),
        )

    register_session_settings_read_tools(
        server,
        runtime,
        _call_with_input_factory,
        read_only=read_only,
    )

    @server.tool(
        name="pandrator_describe_parameters",
        title="Discover filtered Pandrator parameter definitions",
        annotations=read_only,
    )
    def describe_parameters_tool(
        sections: tuple[
            Literal[
                "text",
                "stt",
                "subtitles",
                "correction",
                "translation",
                "tts",
                "audio",
                "rvc",
                "source_cleaning",
                "output",
            ],
            ...,
        ] = (),
        names: tuple[Annotated[str, Field(min_length=1, max_length=50)], ...] = (),
        workflow_kind: NativeNullableEnum[
            Literal["audiobook", "subtitles", "voiceover", "media_edit"]
        ] = None,
        query: Annotated[str | None, Field(max_length=100)] = None,
        limit: Annotated[int, Field(ge=1, le=300)] = 100,
    ) -> dict[str, Any]:
        """Discover only definitions matching at least one supplied filter."""

        return _call_with_input_factory(
            describe_parameters,
            runtime,
            lambda: DescribeParametersInput(
                sections=sections,
                names=names,
                workflow_kind=workflow_kind,
                query=query,
                limit=limit,
            ),
        )

    @server.tool(
        name="pandrator_list_sources",
        title="List reusable Pandrator source assets",
        annotations=read_only,
    )
    def sources_tool(
        state: Literal["current", "trashed"] = "current",
        query: Annotated[str | None, Field(max_length=160)] = None,
        kind: Annotated[str | None, Field(max_length=80)] = None,
        mime_type: Annotated[str | None, Field(max_length=160)] = None,
        limit: Annotated[int, Field(ge=1, le=100)] = 20,
        workspace_id: Annotated[str | None, Field(min_length=1, max_length=80)] = None,
        offset: Annotated[int, Field(ge=0, le=100_000)] = 0,
    ) -> dict[str, Any]:
        """List sources in a workspace, defaulting to your personal workspace."""

        return _call_with_input_factory(
            list_sources,
            runtime,
            lambda: ListSourcesInput(
                workspace_id=workspace_id,
                state=state,
                query=query,
                kind=kind,
                mime_type=mime_type,
                limit=limit,
                offset=offset,
            ),
        )

    @server.tool(
        name="pandrator_create_text_source",
        title="Create and attach a plain-text source",
        annotations=write_action,
    )
    def text_source_create_tool(
        session_id: str,
        text: Annotated[str, Field(min_length=1, max_length=1_000_000)],
        expected_session_revision: Annotated[int, Field(ge=1)],
        idempotency_key: IdempotencyKey,
        filename: Annotated[str, Field(min_length=1, max_length=255)] = "inline.txt",
        role: Literal["primary", "reference", "transcript", "media"] = "primary",
        workspace_id: Annotated[
            str | None,
            Field(
                min_length=1,
                max_length=80,
                description="Source library workspace, matching the target project. Omit for a personal project.",
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Create text in the personal or selected team source library and attach it once."""

        return _call_with_input_factory(
            create_text_source,
            runtime,
            lambda: CreateTextSourceInput(
                session_id=session_id,
                workspace_id=workspace_id,
                text=text,
                filename=filename,
                role=role,
                expected_session_revision=expected_session_revision,
                idempotency_key=idempotency_key,
            ),
        )

    @server.tool(
        name="pandrator_import_local_source",
        title="Import a book or media file",
        annotations=write_action,
    )
    def local_source_import_tool(
        session_id: str,
        root_name: Annotated[str, Field(min_length=1, max_length=80)],
        relative_path: Annotated[str, Field(min_length=1, max_length=2048)],
        expected_session_revision: Annotated[int, Field(ge=1)],
        idempotency_key: IdempotencyKey,
        role: Literal["primary", "reference", "transcript", "media"] = "primary",
        workspace_id: Annotated[
            str | None,
            Field(
                min_length=1,
                max_length=80,
                description="Source library workspace, matching the target project. Omit for a personal project.",
            ),
        ] = None,
        wait_seconds: Annotated[int, Field(ge=0, le=50)] = 45,
    ) -> dict[str, Any]:
        """Import a book file, document, audio or video from an approved local folder to the personal or selected team library and attach it once. A large file goes on after the answer; the same call reports how far it is."""

        return _call_with_input_factory(
            import_local_source,
            runtime,
            lambda: ImportLocalSourceInput(
                session_id=session_id,
                workspace_id=workspace_id,
                root_name=root_name,
                relative_path=relative_path,
                role=role,
                expected_session_revision=expected_session_revision,
                idempotency_key=idempotency_key,
                wait_seconds=wait_seconds,
            ),
        )

    @server.tool(
        name="pandrator_import_source_url",
        title="Import and attach a source from a public URL",
        annotations=revisioned_write_action,
    )
    def source_url_import_tool(
        session_id: Annotated[str, Field(min_length=1, max_length=80)],
        url: Annotated[str, Field(min_length=8, max_length=4_096)],
    ) -> dict[str, Any]:
        """Download a source from a public http(s) URL, such as a video page, on the Pandrator host with yt-dlp. Requires an Administrator, because the host fetches the URL. Every call queues a new download. Returns a work handle; poll it with pandrator_get_work."""

        return _call_with_input_factory(
            import_source_url,
            runtime,
            lambda: ImportSourceUrlInput(
                session_id=session_id,
                url=url,
            ),
        )

    register_transcription_tools(
        server,
        runtime,
        _call_with_validated_input,
        read_only=read_only,
        write_action=write_action,
    )

    register_dispatch_run_tools(
        server,
        runtime,
        _call_with_validated_input,
        read_only=read_only,
        write_action=write_action,
    )

    @server.tool(
        name="pandrator_request_subtitle_evidence",
        title="Escalate a subtitle cue for audio evidence",
        annotations=write_action,
    )
    def subtitle_evidence_request_tool(
        session_id: Annotated[str, Field(min_length=1, max_length=80)],
        source_artifact_id: Annotated[str, Field(min_length=1, max_length=80)],
        cue_id: Annotated[int, Field(ge=1)],
        reason: Annotated[str, Field(min_length=1, max_length=4_000)],
        routes: Annotated[
            list[EvidenceRoute],
            Field(min_length=1, max_length=8),
        ],
        idempotency_key: IdempotencyKey,
        padding_before_ms: Annotated[int, Field(ge=0, le=15_000)] = 2_000,
        padding_after_ms: Annotated[int, Field(ge=0, le=15_000)] = 2_000,
        force_refresh: bool = False,
        audio_model_ids: Annotated[list[str] | None, Field(max_length=3)] = None,
    ) -> dict[str, Any]:
        """Queue independent, bounded re-transcriptions for one exact cue."""

        return _call_with_validated_input(
            request_subtitle_evidence,
            runtime,
            RequestSubtitleEvidenceInput,
            {
                key: value
                for key, value in locals().items()
                if key in RequestSubtitleEvidenceInput.model_fields and value is not None
            },
        )

    @server.tool(
        name="pandrator_get_subtitle_evidence",
        title="Inspect subtitle audio evidence",
        annotations=read_only,
    )
    def subtitle_evidence_get_tool(
        evidence_id: str,
        response_mode: Literal["standard", "structured"] = "standard",
        detail: Literal["summary", "full"] = "summary",
    ) -> dict[str, Any]:
        """Read candidate transcripts, provenance, timing, and cost status."""

        envelope = _call_with_input_factory(
            get_subtitle_evidence,
            runtime,
            lambda: GetSubtitleEvidenceInput(evidence_id=evidence_id, detail=detail),
        )
        return _response(envelope, response_mode)

    @server.tool(
        name="pandrator_resolve_subtitle_evidence",
        title="Resolve subtitle audio evidence",
        annotations=write_action,
    )
    def subtitle_evidence_resolve_tool(
        session_id: Annotated[str, Field(min_length=1, max_length=80)],
        evidence_id: Annotated[str, Field(min_length=1, max_length=120)],
        action: Literal["accepted", "edited", "deleted", "uncertain", "dismissed"],
        idempotency_key: IdempotencyKey,
        candidate_id: Annotated[
            str | None,
            Field(min_length=1, max_length=120),
        ] = None,
        text: Annotated[str | None, Field(max_length=16_000)] = None,
        note: Annotated[str, Field(max_length=4_000)] = "",
        expected_revision: Annotated[str | None, Field(pattern=r"^[0-9a-f]{64}$")] = None,
    ) -> dict[str, Any]:
        """Record an evidence decision. Use the latest record revision when collaboration is enabled."""

        return _call_with_input_factory(
            resolve_subtitle_evidence,
            runtime,
            lambda: ResolveSubtitleEvidenceInput(
                session_id=session_id,
                evidence_id=evidence_id,
                action=action,
                candidate_id=candidate_id,
                text=text,
                note=note,
                expected_revision=expected_revision,
                idempotency_key=idempotency_key,
            ),
        )

    register_dispatch_batch_tools(
        server,
        runtime,
        _call_with_validated_input,
        _response,
        read_only=read_only,
        write_action=write_action,
    )

    register_source_cleaning_dispatch_tools(
        server,
        runtime,
        _call_with_validated_input,
        _response,
        read_only=read_only,
        write_action=write_action,
    )

    register_speech_optimization_dispatch_tools(
        server,
        runtime,
        _call_with_validated_input,
        _response,
        read_only=read_only,
        write_action=write_action,
    )

    register_media_edit_dispatch_tools(
        server,
        runtime,
        _call_with_validated_input,
        _response,
        read_only=read_only,
        write_action=write_action,
    )

    register_session_setup_tools(
        server,
        runtime,
        _call_with_input_factory,
        write_action=write_action,
    )

    register_session_settings_write_tools(
        server,
        runtime,
        _call_with_input_factory,
        write_action=write_action,
    )

    @server.tool(
        name="pandrator_delete_output",
        title="Permanently delete one session output file",
        annotations=destructive_action,
    )
    def output_delete_tool(
        session_id: Annotated[str, Field(min_length=1, max_length=80)],
        artifact_id: Annotated[str, Field(min_length=1, max_length=80)],
    ) -> dict[str, Any]:
        """Permanently remove only the requested output file by artifact ID."""

        return _call_with_input_factory(
            delete_output,
            runtime,
            lambda: DeleteOutputInput(
                session_id=session_id,
                artifact_id=artifact_id,
            ),
        )

    @server.tool(
        name="pandrator_plan_workflow",
        title="Plan an audiobook, dub, subtitles or narration",
        annotations=revisioned_write_action,
    )
    def workflow_plan_tool(
        session_id: str,
        target_stage: Literal[
            "transcribe",
            "correct",
            "translate",
            "clean_source",
            "prepare_text",
            "optimize_tts",
            "generate_audio",
            "export",
        ] = "generate_audio",
        overrides: dict[str, Any] | None = None,
        expires_in_minutes: Annotated[
            int,
            Field(ge=1, le=60),
        ] = 30,
        continuation: bool = True,
        reuse_stages: Annotated[
            list[str] | None,
            Field(
                description=(
                    "Prerequisite stages to keep even if their settings or source "
                    "changed, such as an accepted passive correction or translation."
                )
            ),
        ] = None,
        rerun_stages: Annotated[
            list[str] | None,
            Field(
                description="Prerequisite stages to run again even if their results are current."
            ),
        ] = None,
        view: Literal["summary", "full"] = "summary",
        response_mode: Literal["standard", "structured"] = "standard",
    ) -> dict[str, Any]:
        """Plan how to turn text into speech, generate narration audio, make an audiobook, dub a video, translate subtitles or export an output. Creates an immutable plan snapshot; use continuation=false for export-only work."""

        envelope = _call_with_input_factory(
            plan_workflow,
            runtime,
            lambda: PlanWorkflowInput(
                session_id=session_id,
                target_stage=target_stage,
                overrides=overrides or {},
                expires_in_minutes=expires_in_minutes,
                continuation=continuation,
                reuse_stages=reuse_stages or [],
                rerun_stages=rerun_stages or [],
                view=view,
            ),
        )
        return _response(envelope, response_mode)

    @server.tool(
        name="pandrator_plan_orchestrated_workflow",
        title="Plan a dub or translation workflow",
        annotations=read_only,
    )
    def orchestrated_workflow_plan_tool(
        session_id: Annotated[str, Field(min_length=1, max_length=80)],
        goal: Annotated[str, Field(min_length=1, max_length=1_000)],
        passive_stages: tuple[
            Literal["correction", "translation", "speech_optimization"], ...
        ] = (),
        final_stage: Literal["generate_audio", "export"] = "export",
        generation_run_id: Annotated[str | None, Field(min_length=1, max_length=80)] = None,
        audio_version_side: Literal["before", "after"] = "after",
        overrides: dict[str, Any] | None = None,
        export_mode: Annotated[
            Literal["media", "audio", "subtitles", "text", "video_book"] | None,
            Field(description="Omit to use the project's own."),
        ] = None,
        audio_mode: Annotated[
            Literal["preserve", "mixed", "dubbing_only"] | None,
            Field(
                description=(
                    "Omit to use the session's effective audio mode. `mixed` keeps "
                    "the original soundtrack under the voice; `dubbing_only` "
                    "replaces it."
                )
            ),
        ] = None,
        subtitle_mode: Literal["none", "soft", "burned"] = "none",
        subtitle_text_source: Literal["current", "generation_run", "selected_artifact"] = "current",
        subtitle_selection: Literal["auto", "source", "translation", "dual"] | None = None,
        subtitle_format: Literal["srt", "vtt"] = "srt",
        execution_mode: Literal["serial", "parallel"] = "serial",
        max_parallel_batches: Annotated[int, Field(ge=1, le=8)] = 1,
        context_capsule: DelegationContextCapsuleInput | None = None,
        materialize: bool = False,
        filename: Annotated[str | None, Field(max_length=255)] = None,
        wait_seconds: Annotated[int, Field(ge=0, le=3_600, description=WAIT_DESCRIPTION)] = 0,
        expires_in_minutes: Annotated[int, Field(ge=1, le=60)] = 30,
        packet_format: Literal["standard", "compact"] = "compact",
        response_mode: Literal["standard", "structured"] = "standard",
    ) -> dict[str, Any]:
        """Plan a model-orchestrated workflow to dub a video into another language, translate or correct subtitles, or prepare speech. Describes live-inherited passive loops and the deferred native plan.

        Passive settings are inherited from the live session and safe overrides;
        generated keys identify retries for that resolved procedure. Typed export
        settings affect the native plan, while materialization and filename are
        delivery controls handled after the export artifact exists.
        """

        values = {**locals(), "passive_stages": passive_stages, "final_stage": final_stage}
        envelope = _call_with_validated_input(
            plan_orchestrated_workflow,
            runtime,
            PlanOrchestratedWorkflowInput,
            {
                key: value
                for key, value in values.items()
                if key in PlanOrchestratedWorkflowInput.model_fields and value is not None
            },
        )
        return _response(envelope, response_mode)

    @server.tool(
        name="pandrator_plan_export_variant",
        title="Plan an export of audio, subtitles or video",
        annotations=revisioned_write_action,
    )
    def export_variant_plan_tool(
        session_id: str,
        generation_run_id: Annotated[str | None, Field(max_length=80)] = None,
        current_recordings: Annotated[
            bool,
            Field(
                description=(
                    "Use the recording chosen now for every passage, whichever run made "
                    "it. Leave out generation_run_id."
                )
            ),
        ] = False,
        audio_version_side: Literal["before", "after"] = "after",
        export_mode: Annotated[
            Literal["media", "audio", "subtitles", "text", "video_book"] | None,
            Field(description="Omit to use the project's own."),
        ] = None,
        audio_mode: Annotated[
            Literal["preserve", "mixed", "dubbing_only"] | None,
            Field(
                description=(
                    "Omit to use the session's effective audio mode. `mixed` keeps "
                    "the original soundtrack under the voice; `dubbing_only` "
                    "replaces it."
                )
            ),
        ] = None,
        subtitle_mode: Literal["none", "soft", "burned"] = "none",
        subtitle_text_source: Literal["current", "generation_run", "selected_artifact"] = "current",
        subtitle_selection: Literal["auto", "source", "translation", "dual"] | None = None,
        subtitle_format: Literal["srt", "vtt"] = "srt",
        expires_in_minutes: Annotated[int, Field(ge=1, le=60)] = 30,
        view: Literal["summary", "full"] = "summary",
        response_mode: Literal["standard", "structured"] = "standard",
    ) -> dict[str, Any]:
        """Plan how to export an M4B audiobook file, audio, subtitles or video from existing inputs and audio without upstream language or synthesis stages."""

        envelope = _call_with_input_factory(
            plan_export_variant,
            runtime,
            lambda: PlanExportVariantInput(
                session_id=session_id,
                generation_run_id=generation_run_id,
                current_recordings=current_recordings,
                audio_version_side=audio_version_side,
                export_mode=export_mode,
                audio_mode=audio_mode,
                subtitle_mode=subtitle_mode,
                subtitle_text_source=subtitle_text_source,
                subtitle_selection=subtitle_selection,
                subtitle_format=subtitle_format,
                expires_in_minutes=expires_in_minutes,
                view=view,
            ),
        )
        return _response(envelope, response_mode)

    @server.tool(
        name="pandrator_execute_workflow_plan",
        title="Execute an exact reviewed Pandrator workflow plan",
        annotations=execute_action,
    )
    def workflow_execute_tool(
        plan_id: str,
        plan_digest: str,
        accepted_confirmations: tuple[str, ...],
        idempotency_key: IdempotencyKey,
    ) -> dict[str, Any]:
        """Run a plan to make the audiobook, dub the video, generate narration audio or export the finished file. Consume an unchanged plan once and return its durable work handle."""

        return _call_with_input_factory(
            execute_workflow_plan,
            runtime,
            lambda: ExecuteWorkflowPlanInput(
                plan_id=plan_id,
                plan_digest=plan_digest,
                accepted_confirmations=accepted_confirmations,
                idempotency_key=idempotency_key,
            ),
        )

    @server.tool(
        name="pandrator_list_artifacts",
        title="List Pandrator artifact metadata",
        annotations=read_only,
    )
    def artifacts_tool(
        session_id: str | None = None,
        kind: str | None = None,
        role: str | None = None,
        limit: Annotated[int, Field(ge=1, le=100)] = 20,
        offset: Annotated[int, Field(ge=0, le=MAX_ARTIFACT_LIST_OFFSET)] = 0,
    ) -> dict[str, Any]:
        """List bounded artifact metadata without paths or content.

        The single recordings of passages are left out: ask for them with
        ``role="generation_take"``.
        Newest first. For the next page pass the returned ``next_offset``
        (null on the last page). Each page reads the list as it stands, so an
        artifact made or removed between pages shifts the rest by one: one
        row may repeat or be missed. Narrow by ``session_id``, ``role`` or
        ``kind`` rather than treating a walk as a complete inventory.
        """

        return _call_with_input_factory(
            list_artifacts,
            runtime,
            lambda: ListArtifactsInput(
                session_id=session_id,
                kind=kind,
                role=role,
                limit=limit,
                offset=offset,
            ),
        )

    @server.tool(
        name="pandrator_download_artifact",
        title="Download the finished file",
        annotations=write_action,
    )
    def artifact_download_tool(
        artifact_id: Annotated[str, Field(min_length=1, max_length=80)],
        filename: Annotated[str | None, Field(max_length=255)] = None,
        wait_seconds: Annotated[int, Field(ge=0, le=50)] = 45,
    ) -> dict[str, Any]:
        """Download the finished file to the approved output root: an audiobook, dub or video, subtitles, audio or another immutable artifact without exposing server paths.

        A large file keeps transferring after the answer. The file is there only
        when state is completed: otherwise call again with the same arguments.
        """

        return _call_with_input_factory(
            download_artifact,
            runtime,
            lambda: DownloadArtifactInput(
                artifact_id=artifact_id,
                filename=filename,
                wait_seconds=wait_seconds,
            ),
        )

    @server.tool(
        name="pandrator_get_provider_status",
        title="Inspect Pandrator provider readiness",
        annotations=read_only,
    )
    def providers_tool(
        include_disabled: bool = True,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Inspect approved providers in a workspace; omitted scope uses your personal workspace."""

        return _call_with_input_factory(
            provider_status,
            runtime,
            lambda: ProviderStatusInput(
                include_disabled=include_disabled, workspace_id=workspace_id
            ),
        )

    @server.tool(
        name="pandrator_get_tts_catalog",
        title="Inspect TTS services, models, and voices",
        annotations=read_only,
    )
    def tts_catalog_tool(
        service_id: Annotated[str | None, Field(max_length=160)] = None,
        workspace_id: Annotated[str | None, Field(min_length=1, max_length=80)] = None,
        session_id: Annotated[str | None, Field(min_length=1, max_length=80)] = None,
        include_compatibility: bool = False,
        model: Annotated[str | None, Field(max_length=300)] = None,
        query: Annotated[str | None, Field(max_length=160)] = None,
        available_only: bool = False,
        detail: Literal["summary", "full"] = "summary",
        include_managed_voices: bool = True,
        response_mode: Literal["standard", "structured"] = "standard",
    ) -> dict[str, Any]:
        """Inspect current TTS choices without refreshing service connections."""

        envelope = _call_with_input_factory(
            tts_catalog,
            runtime,
            lambda: TtsCatalogInput(
                service_id=service_id,
                workspace_id=workspace_id,
                session_id=session_id,
                include_compatibility=include_compatibility,
                model=model,
                query=query,
                available_only=available_only,
                detail=detail,
                include_managed_voices=include_managed_voices,
            ),
        )
        return _response(envelope, response_mode)

    @server.tool(
        name="pandrator_refresh_tts_catalog",
        title="Refresh TTS connections",
        annotations=execute_action,
    )
    def tts_catalog_refresh_tool(
        workspace_id: Annotated[str | None, Field(min_length=1, max_length=80)] = None,
        service_id: Annotated[str | None, Field(min_length=1, max_length=160)] = None,
        response_mode: Literal["standard", "structured"] = "standard",
    ) -> dict[str, Any]:
        """Probe configured TTS connections for health and catalogues in a workspace."""

        envelope = _call_with_validated_input(
            refresh_tts_catalog,
            runtime,
            TtsCatalogRefreshInput,
            {"workspace_id": workspace_id, "service_id": service_id},
        )
        return _response(envelope, response_mode)

    @server.tool(
        name="pandrator_get_audio_cpp_catalogue",
        title="Browse the audio.cpp catalogue",
        annotations=read_only,
    )
    def audio_cpp_catalogue_tool(
        category: Annotated[str, Field(max_length=160)] = "",
        family: Annotated[str, Field(max_length=160)] = "",
        query: Annotated[str, Field(max_length=160)] = "",
        language: Annotated[str, Field(max_length=160)] = "",
        capability: Annotated[str, Field(max_length=160)] = "",
        commercial_use: Literal[
            "",
            "permitted",
            "noncommercial",
            "conditional",
            "unknown",
        ] = "",
        recommended_only: bool = False,
        limit: Annotated[int, Field(ge=1, le=100)] = 20,
        offset: Annotated[int, Field(ge=0, le=10_000)] = 0,
        detail: Literal["summary", "full"] = "summary",
    ) -> dict[str, Any]:
        """Browse all versioned audio.cpp families and packages; catalogue presence is not installation or acoustic validation.

        A full answer gives every field of at most eight models.
        """

        return _call_with_validated_input(
            audio_cpp_catalogue,
            runtime,
            AudioCppCatalogueInput,
            {
                "category": category,
                "family": family,
                "query": query,
                "language": language,
                "capability": capability,
                "commercial_use": commercial_use,
                "recommended_only": recommended_only,
                "limit": limit,
                "offset": offset,
                "detail": detail,
            },
        )

    @server.tool(
        name="pandrator_configure_tts",
        title="Choose a voice and speech model",
        annotations=write_action,
    )
    def tts_configure_tool(
        session_id: str,
        service_id: Annotated[str, Field(min_length=1, max_length=160)],
        expected_revision: Annotated[int, Field(ge=0)],
        idempotency_key: IdempotencyKey,
        model: Annotated[str | None, Field(max_length=300)] = None,
        voice: Annotated[str | None, Field(max_length=300)] = None,
        language: Annotated[
            str | None,
            Field(min_length=2, max_length=40),
        ] = None,
        style_instructions: Annotated[
            str | None,
            Field(max_length=12_000),
        ] = None,
        tts_context_mode: NativeNullableEnum[Literal["off", "before", "both"]] = None,
        performance_context_before: Annotated[int | None, Field(ge=0, le=20)] = None,
        performance_context_after: Annotated[int | None, Field(ge=0, le=20)] = None,
        performance_context_max_chars: Annotated[int | None, Field(ge=0, le=16_000)] = None,
        performance_allow_vocalizations: bool | None = None,
        elevenlabs_voice_settings: ElevenLabsVoiceSettingsInput | None = None,
    ) -> dict[str, Any]:
        """Choose a voice, speech model and language for narration or dubbing by exact catalog IDs, updating only the session's TTS override."""

        return _call_with_input_factory(
            configure_tts,
            runtime,
            lambda: ConfigureTtsInput(
                session_id=session_id,
                service_id=service_id,
                model=model,
                voice=voice,
                language=language,
                style_instructions=style_instructions,
                tts_context_mode=tts_context_mode,
                performance_context_before=performance_context_before,
                performance_context_after=performance_context_after,
                performance_context_max_chars=performance_context_max_chars,
                performance_allow_vocalizations=performance_allow_vocalizations,
                elevenlabs_voice_settings=elevenlabs_voice_settings,
                expected_revision=expected_revision,
                idempotency_key=idempotency_key,
            ),
        )

    @server.tool(
        name="pandrator_get_voice_catalog",
        title="Inspect the Pandrator voice catalog",
        annotations=read_only,
    )
    def voices_tool(
        workspace_id: Annotated[str | None, Field(min_length=1, max_length=80)] = None,
        session_id: Annotated[str | None, Field(min_length=1, max_length=80)] = None,
        query: Annotated[str, Field(max_length=300)] = "",
        language: Annotated[str, Field(max_length=40)] = "",
        accent: Annotated[str, Field(max_length=80)] = "",
        voice_category: Literal["", "male", "female", "androgynous", "unspecified"] = "",
        pitch: Literal["", "low", "mid", "high"] = "",
        perceived_age: Literal["", "childlike", "youthful", "adult", "older"] = "",
        texture: Annotated[str, Field(max_length=40)] = "",
        delivery_preset: Annotated[str, Field(max_length=40)] = "",
        tag: Annotated[str, Field(max_length=40)] = "",
        use_case: Annotated[str, Field(max_length=40)] = "",
        collection_id: Annotated[str, Field(max_length=160)] = "",
        kind: Literal["all", "managed", "provider"] = "all",
        origin: Annotated[str, Field(max_length=40)] = "",
        service_id: Annotated[str, Field(max_length=160)] = "",
        model: Annotated[str, Field(max_length=200)] = "",
        ready_only: bool = False,
        reviewed_only: bool = False,
        sort: Literal["relevance", "name", "recently_added", "recently_updated"] = "relevance",
        limit: Annotated[int, Field(ge=1, le=200)] = 30,
        cursor: Annotated[str | None, Field(max_length=1024)] = None,
        view: Literal["full", "compact"] = "compact",
        fields: Annotated[
            list[VoiceCatalogField] | None, Field(min_length=1, max_length=20)
        ] = None,
        response_mode: Literal["standard", "structured"] = "standard",
    ) -> dict[str, Any]:
        """Inspect the normalized voice catalog with bounded filters and cursors.

        Each voice comes with the facts needed to choose it. view="full" adds the
        profile, facets and collections.
        """

        envelope = _call_with_input_factory(
            voice_catalog,
            runtime,
            lambda: VoiceCatalogInput(
                workspace_id=workspace_id,
                session_id=session_id,
                query=query,
                language=language,
                accent=accent,
                voice_category=voice_category,
                pitch=pitch,
                perceived_age=perceived_age,
                texture=texture,
                delivery_preset=delivery_preset,
                tag=tag,
                use_case=use_case,
                collection_id=collection_id,
                kind=kind,
                origin=origin,
                service_id=service_id,
                model=model,
                ready_only=ready_only,
                reviewed_only=reviewed_only,
                sort=sort,
                limit=limit,
                cursor=cursor,
                view=view,
                fields=fields,
            ),
        )
        return _response(envelope, response_mode)

    register_generation_plan_tools(
        server,
        runtime,
        _call,
        _call_with_validated_input,
        read_only=read_only,
        write_action=write_action,
        response=_response,
    )

    @server.tool(
        name="pandrator_adopt_subtitle_source",
        title="Adopt an existing managed subtitle source",
        annotations=write_action,
    )
    def adopt_subtitle_source_tool(
        session_id: str,
        source_asset_id: str,
        idempotency_key: IdempotencyKey,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        """Materialize a timed subtitle revision from an attached primary SRT/VTT, without another upload. Identical content is reused; reviewed derivatives are preserved."""
        return _call_with_validated_input(
            adopt_subtitle_source,
            runtime,
            AdoptSubtitleSourceInput,
            {
                key: value
                for key, value in locals().items()
                if key in AdoptSubtitleSourceInput.model_fields
            },
        )

    register_generation_execution_tools(
        server,
        runtime,
        _call,
        _call_with_validated_input,
        write_action=write_action,
        execute_action=execute_action,
        response=_response,
    )

    @server.tool(
        name="pandrator_list_work",
        title="List durable Pandrator work",
        annotations=read_only,
    )
    def work_list_tool(
        session_id: str | None = None,
        kinds: tuple[str, ...] = (),
        states: tuple[str, ...] = (),
        limit: Annotated[int, Field(ge=1, le=99)] = 20,
        response_mode: Literal["standard", "structured"] = "standard",
    ) -> dict[str, Any]:
        """List payload-free, redacted durable work projections."""

        envelope = _call_with_input_factory(
            list_work,
            runtime,
            lambda: ListWorkInput(
                session_id=session_id,
                kinds=kinds,
                states=states,
                limit=limit,
            ),
        )
        return _response(envelope, response_mode)

    @server.tool(
        name="pandrator_get_work",
        title="Check progress of a job or why it failed",
        annotations=read_only,
    )
    def work_get_tool(
        work_id: str,
        work_type: Literal["job", "manager_operation"] = "job",
        include_events: bool = False,
        event_limit: Annotated[int, Field(ge=1, le=200)] = 50,
        wait_seconds: Annotated[int, Field(ge=0, le=3_600, description=WAIT_DESCRIPTION)] = 0,
        response_mode: Literal["standard", "structured"] = "standard",
    ) -> dict[str, Any]:
        """Check progress of a job, wait for running work to finish or find out why a job failed. Inspect durable work, optionally polling until terminal or the wait deadline."""

        envelope = _call_with_input_factory(
            get_work,
            runtime,
            lambda: GetWorkInput(
                work_type=work_type,
                work_id=work_id,
                include_events=include_events,
                event_limit=event_limit,
                wait_seconds=wait_seconds,
            ),
        )
        return _response(envelope, response_mode)

    @server.tool(
        name="pandrator_get_work_log",
        title="Inspect a redacted Pandrator work log",
        annotations=read_only,
    )
    def work_log_tool(
        work_id: str,
        work_type: Literal["job", "manager_operation"] = "job",
        after: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
        full: Annotated[bool, Field(description="With every field, and a traceback.")] = False,
        response_mode: Literal["standard", "structured"] = "standard",
    ) -> dict[str, Any]:
        """Read the redacted log of a job from its beginning, or Manager task summaries. The newest lines come with pandrator_get_work(include_events=true)."""

        envelope = _call_with_input_factory(
            get_work_log,
            runtime,
            lambda: GetWorkLogInput(
                work_type=work_type,
                work_id=work_id,
                after=after,
                limit=limit,
                full=full,
            ),
        )
        return _response(envelope, response_mode)

    @server.tool(
        name="pandrator_cancel_work",
        title="Cancel durable Pandrator work",
        annotations=execute_action,
    )
    def work_cancel_tool(
        work_id: str,
        idempotency_key: IdempotencyKey,
        work_type: Literal["job", "manager_operation"] = "job",
    ) -> dict[str, Any]:
        """Request retry-safe cancellation for one exact application job."""

        return _call_with_input_factory(
            cancel_work,
            runtime,
            lambda: CancelWorkInput(
                work_type=work_type,
                work_id=work_id,
                idempotency_key=idempotency_key,
            ),
        )

    @server.tool(
        name="pandrator_manager_status",
        title="Inspect Pandrator Manager status",
        annotations=read_only,
    )
    def manager_status_tool(
        detail: Literal["summary", "full"] = "summary",
        response_mode: Literal["standard", "structured"] = "standard",
    ) -> dict[str, Any]:
        """Inspect Manager state through the target's approved gateway."""

        envelope = _call_with_input_factory(
            manager_status,
            runtime,
            lambda: ManagerStatusInput(detail=detail),
        )
        return _response(envelope, response_mode)

    @server.tool(
        name="pandrator_manager_doctor",
        title="Inspect Pandrator Manager diagnostics",
        annotations=read_only,
    )
    def manager_doctor_tool() -> dict[str, Any]:
        """Inspect Manager host diagnostics without making repairs."""

        return _call(manager_doctor, runtime)

    @server.tool(
        name="pandrator_plan_component_change",
        title="Preview an exact Manager component plan",
        annotations=read_only,
    )
    def manager_plan_tool(
        kind: Literal["install", "update", "repair", "remove"],
        components: tuple[ManagerDesiredComponentInput, ...],
        expected_revision: Annotated[int, Field(ge=0)],
        idempotency_key: IdempotencyKey,
    ) -> dict[str, Any]:
        """Create a bounded immutable Manager plan for exact components."""

        return _call_with_input_factory(
            plan_component_change,
            runtime,
            lambda: PlanComponentChangeInput(
                kind=kind,
                components=components,
                expected_revision=expected_revision,
                idempotency_key=idempotency_key,
            ),
        )

    @server.tool(
        name="pandrator_execute_component_plan",
        title="Execute an exact reviewed Manager component plan",
        annotations=execute_action,
    )
    def manager_execute_plan_tool(
        plan_id: str,
        plan_digest: str,
        accepted_confirmations: tuple[str, ...],
        idempotency_key: IdempotencyKey,
    ) -> dict[str, Any]:
        """Submit only the exact Manager plan digest the user reviewed."""

        return _call_with_input_factory(
            execute_component_plan,
            runtime,
            lambda: ExecuteComponentPlanInput(
                plan_id=plan_id,
                plan_digest=plan_digest,
                accepted_confirmations=accepted_confirmations,
                idempotency_key=idempotency_key,
            ),
        )

    @server.tool(
        name="pandrator_control_runtime",
        title="Control Pandrator or managed service runtime",
        annotations=execute_action,
    )
    def manager_runtime_tool(
        action: Literal["start", "stop", "restart"],
        runtime_target: Literal[
            "application",
            "managed_services",
        ],
        service_ids: tuple[str, ...],
        confirmation: Literal["runtime-control"],
        idempotency_key: IdempotencyKey,
    ) -> dict[str, Any]:
        """Perform one explicitly reviewed, idempotent runtime action."""

        return _call_with_input_factory(
            control_runtime,
            runtime,
            lambda: ControlRuntimeInput(
                action=action,
                runtime_target=runtime_target,
                service_ids=service_ids,
                confirmation=confirmation,
                idempotency_key=idempotency_key,
            ),
        )

    register_resources(server, runtime, _resource_call, _resource_call_with_input_factory)
    register_prompts(server)

    # The MCP library derives a tool's schema from its flat Python signature and has
    # no public hook for a cross-field constraint. Document the rules without
    # root conditionals that hosts turn into opaque intersection signatures.
    # Strict input validators still enforce every rule at runtime.
    for tool_name in (
        "pandrator_create_dispatch_run",
        "pandrator_create_speech_optimization_dispatch_run",
        "pandrator_plan_orchestrated_workflow",
    ):
        registered_tool = server._tool_manager.get_tool(tool_name)
        if registered_tool is None:  # pragma: no cover - registration invariant
            raise RuntimeError(f"Missing registered MCP tool: {tool_name}")
        native_execution_policy_json_schema(registered_tool.parameters)

    # The native-call extension enforces this before generated argument models
    # can discard extra keys; nested schemas keep their own existing policies.
    for registered_tool in server._tool_manager.list_tools():
        registered_tool.parameters["additionalProperties"] = False
        action = ACTION_CATALOG.get(registered_tool.name)
        if not is_offered(action):
            server.remove_tool(action.name)

    return server
