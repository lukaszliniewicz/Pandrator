"""Fork reviewed work and create language sessions without starting providers."""

from __future__ import annotations

from typing import Any

from ..context import McpRuntime
from ..errors import NextAction
from ..next_steps import follow_work
from ..results import ToolOutcome
from ..schemas.session_branches import (
    CancelTranslationProjectOperationInput,
    CreateTranslationBranchesInput,
    CreateTranslationBranchHoldInput,
    CreateTranslationProjectInput,
    ExecuteTranslationProjectOperationInput,
    ForkSessionInput,
    GetTranslationProjectExportManifestInput,
    GetTranslationProjectInput,
    GetTranslationProjectOperationInput,
    ListTranslationBranchHoldsInput,
    ListTranslationBranchOutputsInput,
    PatchTranslationProjectSettingsInput,
    PreviewTranslationProjectOperationInput,
    ReleaseTranslationBranchHoldInput,
    RequestTranslationProjectExportBundleInput,
    RetryTranslationProjectOperationPreviewInput,
)
from ..waits import bounded_suggestion
from ..work_mapping import application_work_reference
from .session_purge import _register_tool
from .sessions import _safe_setting_value, _session_projection


def fork_session(runtime: McpRuntime, arguments: ForkSessionInput) -> ToolOutcome:
    result = runtime.require_application().fork_session(
        arguments.session_id,
        **arguments.model_dump(exclude={"session_id"}, exclude_none=True),
    )
    return ToolOutcome(
        result={
            "schema_version": "1",
            **_session_projection(result),
            **{
                key: result.get(key)
                for key in (
                    "forked_from_session_id",
                    "checkpoint_artifact_id",
                    "copied_stages",
                    "copied_media_artifact_ids",
                )
            },
        },
        next_actions=[
            NextAction(
                tool="pandrator_get_workflow",
                arguments={"session_id": result["id"]},
                reason="Inspect the independent fork and its copied subtitle/media checkpoints.",
            )
        ],
    )


_SUMMARY_BRANCH_BLOCK_KEYS = (
    "translation",
    "review",
    "speech_plan",
    "voice",
    "generation",
    "exports",
)
_SUMMARY_PROJECT_OMISSIONS = ("branches", "source_settings")


def _branch_summary(branch: dict[str, Any]) -> dict[str, Any]:
    """Reduce one language branch to identity, readiness and current IDs."""

    readiness = branch.get("readiness")
    blocks: dict[str, Any] = {}
    if isinstance(readiness, dict):
        for key in _SUMMARY_BRANCH_BLOCK_KEYS:
            block = readiness.get(key)
            if not isinstance(block, dict):
                continue
            if key == "exports":
                blocks[key] = {
                    name: {
                        "status": item.get("status"),
                        "reasons": list(item.get("reasons") or []),
                    }
                    for name, item in block.items()
                    if isinstance(item, dict)
                }
                continue
            blocks[key] = {
                "status": block.get("status"),
                "reasons": list(block.get("reasons") or []),
            }
    result: dict[str, Any] = {
        key: branch.get(key)
        for key in (
            "id",
            "session_id",
            "name",
            "workflow_kind",
            "target_language",
            "status",
            "translation_status",
            "target_language_matches_settings",
            "effective_target_language",
            "source_checkpoint_artifact_id",
            "holds",
        )
        if key in branch
    }
    if isinstance(readiness, dict):
        result["readiness"] = blocks
    readiness_blocks = readiness if isinstance(readiness, dict) else {}
    review = readiness_blocks.get("review")
    review = review if isinstance(review, dict) else {}
    speech_plan = readiness_blocks.get("speech_plan")
    speech_plan = speech_plan if isinstance(speech_plan, dict) else {}
    generation = readiness_blocks.get("generation")
    generation = generation if isinstance(generation, dict) else {}
    current_ids = {
        "subtitle_artifact_id": branch.get("translation_artifact_id") or review.get("artifact_id"),
        "active_translation_run_id": branch.get("active_translation_run_id"),
        # Left by an assistant: to be continued with a claim, or ended.
        "idle_dispatch_run_id": branch.get("idle_dispatch_run_id"),
        "speech_plan_revision_id": speech_plan.get("revision_id"),
        "generation_run_id": generation.get("generation_run_id"),
    }
    result.update({key: value for key, value in current_ids.items() if value})
    return result


def _translation_project_summary(payload: dict[str, Any]) -> dict[str, Any]:
    """Project a multilingual project without every branch's settings provenance."""

    result = {key: value for key, value in payload.items() if key not in {"project", "setup"}}
    omitted = ["setup"] if "setup" in payload else []
    project = payload.get("project")
    if not isinstance(project, dict):
        if "project" in payload:
            result["project"] = project
        result["view"] = "summary"
        result["omitted"] = omitted
        return result
    summary = {
        key: value
        for key, value in project.items()
        if key not in {*_SUMMARY_PROJECT_OMISSIONS, "source_status"}
    }
    omitted.extend(f"project.{key}" for key in _SUMMARY_PROJECT_OMISSIONS if key in project)
    source_status = project.get("source_status")
    if isinstance(source_status, dict):
        summary["source_changed"] = bool(source_status.get("source_changed"))
        summary["source_reasons"] = list(source_status.get("reasons") or [])
        omitted.append("project.source_status")
    branches = project.get("branches")
    if isinstance(branches, list):
        summary["branch_count"] = len(branches)
        summary["branches"] = [
            _branch_summary(branch) for branch in branches[:100] if isinstance(branch, dict)
        ]
        omitted.append("project.branches[].settings")
        omitted.append("project.branches[].readiness ids and progress")
    result["project"] = summary
    result["view"] = "summary"
    result["omitted"] = omitted
    return result


def get_translation_project(
    runtime: McpRuntime,
    arguments: GetTranslationProjectInput,
) -> ToolOutcome:
    payload = runtime.require_application().get_translation_project(arguments.session_id)
    if arguments.view == "full":
        return ToolOutcome(result={"schema_version": "1", **payload})
    return ToolOutcome(result={"schema_version": "1", **_translation_project_summary(payload)})


def create_translation_project(
    runtime: McpRuntime,
    arguments: CreateTranslationProjectInput,
) -> ToolOutcome:
    """Admit a project creation as durable work and return its handle."""

    application = runtime.require_application()
    job = application.create_translation_project(
        arguments.session_id,
        checkpoint_artifact_id=arguments.checkpoint_artifact_id,
        expected_revision=arguments.expected_revision,
        idempotency_key=arguments.idempotency_key,
        name=arguments.name,
        create_planned_branches=arguments.create_planned_branches,
        run_as_job=True,
    )
    work = application_work_reference(job)
    work_id = str(job.get("id") or job.get("job_id") or job.get("work_id") or "")
    return ToolOutcome(
        result={"schema_version": "1", **job},
        work=work,
        next_actions=[
            follow_work(
                work_id,
                wait_seconds=bounded_suggestion(runtime, None),
                reason=(
                    "Poll the durable creation until it succeeds; forking every "
                    "language session can take a minute or more."
                ),
            ),
            NextAction(
                tool="pandrator_get_translation_project",
                arguments={"session_id": arguments.session_id},
                reason="Read the created project, its branches and their languages once the work succeeds.",
            ),
        ],
    )


def create_translation_branches(
    runtime: McpRuntime,
    arguments: CreateTranslationBranchesInput,
) -> ToolOutcome:
    result = runtime.require_application().create_translation_branches(
        arguments.project_id,
        **arguments.model_dump(exclude={"project_id", "view"}, mode="json", exclude_none=True),
    )
    if arguments.view == "summary":
        result = _translation_project_summary(result)
    return ToolOutcome(result={"schema_version": "1", **result})


def preview_translation_project_operation(
    runtime: McpRuntime,
    arguments: PreviewTranslationProjectOperationInput,
) -> ToolOutcome:
    result = runtime.require_application().preview_translation_project_operation(
        arguments.project_id,
        selected_branch_ids=arguments.selected_branch_ids,
        expected_project_revision=arguments.expected_project_revision,
        action=arguments.action,
        export_kind=arguments.export_kind,
        expected_translation_artifact_ids=arguments.expected_translation_artifact_ids,
        outputs=(
            [str(value) for value in arguments.outputs] if arguments.outputs is not None else None
        ),
        override_hold_ids=arguments.override_hold_ids,
        override_note=arguments.override_note,
        mode=arguments.mode,
        idempotency_key=arguments.idempotency_key,
    )
    return ToolOutcome(result={"schema_version": "1", **result})


def get_translation_project_operation(
    runtime: McpRuntime,
    arguments: GetTranslationProjectOperationInput,
) -> ToolOutcome:
    application = runtime.require_application()
    if arguments.project_id is not None:
        result = application.list_translation_project_operations(arguments.project_id)
    else:
        assert arguments.operation_id is not None
        result = application.get_translation_project_operation(arguments.operation_id)
    return ToolOutcome(result={"schema_version": "1", **result})


def execute_translation_project_operation(
    runtime: McpRuntime,
    arguments: ExecuteTranslationProjectOperationInput,
) -> ToolOutcome:
    result = runtime.require_application().execute_translation_project_operation(
        arguments.operation_id,
        preview_digest=arguments.preview_digest,
        accepted_confirmations=arguments.accepted_confirmations,
        idempotency_key=arguments.idempotency_key,
    )
    return ToolOutcome(result={"schema_version": "1", **result})


def cancel_translation_project_operation(
    runtime: McpRuntime,
    arguments: CancelTranslationProjectOperationInput,
) -> ToolOutcome:
    result = runtime.require_application().cancel_translation_project_operation(
        arguments.operation_id,
        idempotency_key=arguments.idempotency_key,
    )
    return ToolOutcome(result={"schema_version": "1", **result})


def retry_translation_project_operation_preview(
    runtime: McpRuntime,
    arguments: RetryTranslationProjectOperationPreviewInput,
) -> ToolOutcome:
    result = runtime.require_application().retry_translation_project_operation_preview(
        arguments.operation_id,
        expected_project_revision=arguments.expected_project_revision,
        idempotency_key=arguments.idempotency_key,
    )
    return ToolOutcome(result={"schema_version": "1", **result})


def get_translation_project_export_manifest(
    runtime: McpRuntime,
    arguments: GetTranslationProjectExportManifestInput,
) -> ToolOutcome:
    result = runtime.require_application().get_translation_project_export_manifest(
        arguments.operation_id
    )
    return ToolOutcome(result={"schema_version": "1", **result})


def request_translation_project_export_bundle(
    runtime: McpRuntime,
    arguments: RequestTranslationProjectExportBundleInput,
) -> ToolOutcome:
    result = runtime.require_application().request_translation_project_export_bundle(
        arguments.operation_id,
        expected_manifest_digest=arguments.expected_manifest_digest,
        idempotency_key=arguments.idempotency_key,
    )
    return ToolOutcome(result={"schema_version": "1", **result})


def create_translation_branch_hold(
    runtime: McpRuntime,
    arguments: CreateTranslationBranchHoldInput,
) -> ToolOutcome:
    result = runtime.require_application().create_translation_branch_hold(
        arguments.branch_id,
        holder=arguments.holder,
        ref=arguments.ref,
        label=arguments.label,
        expires_at=arguments.expires_at,
        request_key=arguments.request_key,
    )
    return ToolOutcome(result={"schema_version": "1", **result})


def release_translation_branch_hold(
    runtime: McpRuntime,
    arguments: ReleaseTranslationBranchHoldInput,
) -> ToolOutcome:
    result = runtime.require_application().release_translation_branch_hold(
        arguments.branch_id,
        arguments.hold_id,
        expected_revision=arguments.expected_revision,
        note=arguments.note,
    )
    return ToolOutcome(result={"schema_version": "1", **result})


def list_translation_branch_holds(
    runtime: McpRuntime,
    arguments: ListTranslationBranchHoldsInput,
) -> ToolOutcome:
    result = runtime.require_application().list_translation_branch_holds(
        arguments.branch_id, include=arguments.include
    )
    return ToolOutcome(result={"schema_version": "1", **result})


def list_translation_branch_outputs(
    runtime: McpRuntime,
    arguments: ListTranslationBranchOutputsInput,
) -> ToolOutcome:
    result = runtime.require_application().list_translation_branch_outputs(
        arguments.branch_id, kind=arguments.kind
    )
    return ToolOutcome(result={"schema_version": "1", **result})


def patch_translation_project_settings(
    runtime: McpRuntime,
    arguments: PatchTranslationProjectSettingsInput,
) -> ToolOutcome:
    result = runtime.require_application().patch_translation_project_settings(
        **arguments.model_dump()
    )
    return ToolOutcome(
        result={
            "schema_version": "1",
            "project_id": arguments.project_id,
            "section": arguments.section,
            "languages": [
                {**item, "changed": _safe_setting_value(item.get("changed") or {})}
                for item in result.get("languages") or []
            ],
        }
    )


def register_session_branch_tools(
    server,
    runtime,
    validated_call,
    *,
    read_only,
    write_action,
    revisioned_write_action,
) -> None:
    actions = (
        (
            ForkSessionInput,
            fork_session,
            "pandrator_fork_session",
            "Fork a reviewed session",
            "Fork an exact correction/translation checkpoint. Copy its edited base video and "
            "evidence by default; generated voices and exports stay independent.",
            write_action,
        ),
        (
            GetTranslationProjectInput,
            get_translation_project,
            "pandrator_get_translation_project",
            "Inspect a multilingual project",
            "Inspect the pinned corrected source and bounded independent language branches "
            "for a source or branch session.",
            read_only,
        ),
        (
            CreateTranslationProjectInput,
            create_translation_project,
            "pandrator_create_translation_project",
            "Create a multilingual project",
            "Queue creation of a pinned multilingual project and return its work handle; "
            "use pandrator_get_work until it succeeds, then pandrator_get_translation_project. "
            "Pin an exact corrected source and edited timeline for a multilingual project. "
            "Set create_planned_branches to create the saved session language plan atomically. "
            "Planned branches use automatic target-language subtitle profiles by default; "
            "set carry_source_subtitle_settings in the saved setup to preserve current source settings. "
            "Does not translate or start synthesis.",
            write_action,
        ),
        (
            CreateTranslationBranchesInput,
            create_translation_branches,
            "pandrator_create_translation_branches",
            "Create independent language branches",
            "Atomically create up to 20 language sessions from one pinned project checkpoint. "
            "Each target uses automatic subtitle profiles by default; set its "
            "carry_source_subtitle_settings to true to copy the source's current effective settings. "
            "Run translation, voice review and generation independently in each returned session; "
            "branch runs can proceed in parallel.",
            write_action,
        ),
        (
            PatchTranslationProjectSettingsInput,
            patch_translation_project_settings,
            "pandrator_patch_translation_project_settings",
            "Change settings in every language of a project",
            "Merge one settings section into all (or the named) language projects in one step, "
            "with exceptions per language; if one language is refused, none changes. "
            "The answer lists per language what changed, what was already so and the new "
            "revision. Voice (tts) settings must be changed in each language project.",
            write_action,
        ),
        (
            PreviewTranslationProjectOperationInput,
            preview_translation_project_operation,
            "pandrator_preview_translation_project_operation",
            "Preview a translation-project operation",
            "Create a job-free preview for selected language branches. Review each child's "
            "captured inputs, readiness and required confirmations before execution.",
            write_action,
        ),
        (
            GetTranslationProjectOperationInput,
            get_translation_project_operation,
            "pandrator_get_translation_project_operation",
            "Inspect a translation-project operation",
            "Read the complete redacted operation and child outcomes, including passive "
            "dispatch state, manual-resume requirements and produced artifact downloads. "
            "With project_id instead of operation_id, list the operations you began in that "
            "project, newest first, with action, state, times and counts.",
            read_only,
        ),
        (
            ExecuteTranslationProjectOperationInput,
            execute_translation_project_operation,
            "pandrator_execute_translation_project_operation",
            "Execute a reviewed translation-project preview",
            "Submit only eligible children from the supplied preview digest. Pass only "
            "confirmations the user explicitly accepted; none are inferred automatically.",
            write_action,
        ),
        (
            CancelTranslationProjectOperationInput,
            cancel_translation_project_operation,
            "pandrator_cancel_translation_project_operation",
            "Cancel pending translation-project work",
            "Request cancellation of supported active work and cancel pending children. "
            "Completed children and passive dispatch authority are preserved.",
            write_action,
        ),
        (
            RetryTranslationProjectOperationPreviewInput,
            retry_translation_project_operation_preview,
            "pandrator_retry_translation_project_operation_preview",
            "Preview retries for a translation-project operation",
            "Build a fresh guarded preview for retryable children without executing them. "
            "Completed children remain retained and active or partial passive work requires manual resume. "
            "For refresh_outputs it names the same translations again: after translation_moved make a new "
            "preview with the current translation IDs instead.",
            write_action,
        ),
        (
            GetTranslationProjectExportManifestInput,
            get_translation_project_export_manifest,
            "pandrator_get_translation_project_export_manifest",
            "Inspect a translation-project export manifest",
            "Inspect the complete redacted export manifest, including incomplete branch exports and verified artifact metadata.",
            read_only,
        ),
        (
            RequestTranslationProjectExportBundleInput,
            request_translation_project_export_bundle,
            "pandrator_request_translation_project_export_bundle",
            "Request a translation-project export bundle",
            "Queue or recover the ZIP bundle for the exact current export-manifest digest. This does not start translation or synthesis.",
            write_action,
        ),
        (
            CreateTranslationBranchHoldInput,
            create_translation_branch_hold,
            "pandrator_create_translation_branch_hold",
            "Hold a translation branch for review",
            "Place a live review hold on a translation branch. While it is live, "
            "new generation and dispatch starts on the branch are refused unless "
            "the hold is released or overridden by a refresh operation.",
            write_action,
        ),
        (
            ReleaseTranslationBranchHoldInput,
            release_translation_branch_hold,
            "pandrator_release_translation_branch_hold",
            "Release a translation branch review hold",
            "Release a live review hold with a note at its expected revision. "
            "The release is recorded on the hold with attribution.",
            revisioned_write_action,
        ),
        (
            ListTranslationBranchHoldsInput,
            list_translation_branch_holds,
            "pandrator_list_translation_branch_holds",
            "List a branch's review holds",
            "Read a translation branch's live review holds, or every hold with include=all.",
            read_only,
        ),
        (
            ListTranslationBranchOutputsInput,
            list_translation_branch_outputs,
            "pandrator_list_translation_branch_outputs",
            "List a branch's outputs with their translation lineage",
            "List dubbed audio, dubbed video or subtitle outputs of a translation "
            "branch with the translation artifact and revision each came from.",
            read_only,
        ),
    )
    for model, handler, name, title, description, tool_annotations in actions:
        _register_tool(
            server,
            runtime,
            validated_call,
            model=model,
            handler=handler,
            name=name,
            title=title,
            description=description,
            annotations=tool_annotations,
        )
