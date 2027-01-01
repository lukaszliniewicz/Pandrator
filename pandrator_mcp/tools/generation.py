"""Fine-grained segment inspection, cue editing, take selection, and audio assembly."""

from __future__ import annotations

from typing import Any

from ..context import McpRuntime
from ..errors import NextAction, PandratorMcpError
from ..next_steps import (
    after_an_edit,
    follow_generation_operation,
    follow_work,
    speech_plan_review,
)
from ..results import ToolOutcome
from ..schemas.common import WarningMessage
from ..schemas.generation import (
    AdoptSubtitleSourceInput,
    AssembleGenerationRunInput,
    GenerateSpeechPlanInput,
    GenerationSegmentBatchChangesInput,
    ListGenerationSegmentsInput,
    ListSpeechPlanRevisionsInput,
    PrepareSpeechPlanInput,
    RegenerateSegmentsInput,
    RepairGenerationTimingInput,
    ReviewSpeechPlanInput,
    ReviseSpeechBlockPlanBatchInput,
    ReviseSpeechBlockPlanInput,
    SelectTakeInput,
    SpeechPlanStatusInput,
    UpdateGenerationSegmentInput,
    UpdateGenerationSegmentsInput,
)
from ..work_mapping import application_work_reference

_RETAINED_VOICE_BINDING_DEFAULTS: dict[str, str | None] = {
    "voice_id": None,
    "voice": "",
    "voice_description": "",
    "service": None,
    "model": None,
}
_RETAINED_VOICE_NULLABLE_BINDING_FIELDS = frozenset({"voice_id", "service", "model"})


def _retained_voice_projection(segment: dict[str, Any]) -> dict[str, Any] | None:
    """Copy only the public saved voice choice, never its retained material."""

    if "retained_voice" not in segment:
        return None
    retained = segment["retained_voice"]
    if not isinstance(retained, dict):
        return None
    binding_value = retained.get("binding")
    if not isinstance(binding_value, dict):
        return None

    binding: dict[str, str | None] = {}
    for field, default in _RETAINED_VOICE_BINDING_DEFAULTS.items():
        value = binding_value.get(field, default)
        if field in _RETAINED_VOICE_NULLABLE_BINDING_FIELDS:
            if value is not None and type(value) is not str:
                return None
        elif type(value) is not str:
            return None
        binding[field] = value

    public: dict[str, str] = {}
    for field in ("display_name", "adapter", "model"):
        value = retained.get(field)
        if type(value) is not str:
            return None
        public[field] = value
    return {
        "binding": binding,
        "display_name": public["display_name"],
        "adapter": public["adapter"],
        "model": public["model"],
    }


def _generation_timeout_actions(error, arguments, *, tool: str) -> None:
    if arguments.admission:
        work_id = error.details.get("work_id") or error.details.get("job_id")
        actions = (
            [follow_generation_operation(work_id)] if isinstance(work_id, str) and work_id else []
        )
    else:
        actions = [
            NextAction(
                tool="pandrator_list_generation_runs",
                arguments={"session_id": arguments.session_id, "limit": 5},
                reason="Inspect recent runs to learn whether the timed-out request queued work.",
            )
        ]
    actions.append(
        NextAction(
            tool=tool,
            arguments=arguments.model_dump(mode="json", exclude_unset=True),
            reason="Replay only the exact original inputs with the same idempotency key.",
        )
    )
    error.next_actions = actions


def _generation_operation_action(work_id: str) -> NextAction:
    return follow_generation_operation(work_id)


# What the server sends for a take and for a block. The full view passes on these.
_TAKE_KEYS = (
    "status",
    "kind",
    "is_active",
    "is_current",
    "duration_ms",
    "artifact_id",
    "generation_run_id",
    "created_at",
    "rendered_voices",
    "assembly_silences",
)
_PRESENT_SEGMENT_KEYS = (
    "history_take_id",
    "effective_take",
    "active_take_id",
    "take_count",
    "has_usable_take",
    "audio_reuse_reason",
    "has_reusable_take",
    "marked",
    "passage_structure",
    "speech_annotation",
    "speech_annotation_xml",
    "failure",
    "merge_blocked_reason",
    "assembly_silence_after_ms",
)


def _segment_projection(segment: dict[str, Any]) -> dict[str, Any]:
    takes = segment.get("takes") or []
    retained_voice = _retained_voice_projection(segment)
    safe_takes = [
        {
            "id": str(take.get("id") or ""),
            **{key: take[key] for key in _TAKE_KEYS if key in take},
        }
        for take in takes
        if isinstance(take, dict)
    ]
    return {
        "id": str(segment.get("id") or ""),
        **(
            {"previous_segment_id": segment["previous_segment_id"]}
            if segment.get("previous_segment_id")
            else {}
        ),
        "ordinal": segment.get("ordinal"),
        "revision": segment.get("revision"),
        "status": segment.get("status"),
        "speaker": segment.get("speaker"),
        "node_kind": segment.get("node_kind"),
        "silence_after_ms": segment.get("silence_after_ms"),
        "paragraph_break_after": segment.get("paragraph_break_after"),
        "source_segment_ids": segment.get("source_segment_ids") or [],
        "alignment_group": segment.get("alignment_group"),
        "text": segment.get("text"),
        "optimized_text": segment.get("optimized_text"),
        "removed": segment.get("removed"),
        "speech_block_provenance": segment.get("speech_block_provenance") or {},
        "speech_plan": segment.get("speech_plan") or {},
        "optimization_status": segment.get("optimization_status"),
        "optimization_model": segment.get("optimization_model"),
        "optimization_reviewed": segment.get("optimization_reviewed"),
        "voice_id": segment.get("voice_id"),
        "voice": segment.get("voice"),
        "language": segment.get("language"),
        **{key: segment[key] for key in _PRESENT_SEGMENT_KEYS if key in segment},
        "takes": safe_takes,
        **({"retained_voice": retained_voice} if retained_voice is not None else {}),
    }


def _generation_segment_update_projection(segment: dict[str, Any]) -> dict[str, Any]:
    """Keep update receipts compact while retaining current row revisions."""

    fields = (
        "id",
        "previous_segment_id",
        "plan_revision_id",
        "active_take_id",
        "silence_after_ms",
        "marked",
        "ordinal",
        "revision",
        "status",
        "text",
        "optimized_text",
        "removed",
        "voice_id",
        "voice",
        "language",
    )
    result = {field: segment[field] for field in fields if field in segment}
    retained_voice = _retained_voice_projection(segment)
    if retained_voice is not None:
        result["retained_voice"] = retained_voice
    return result


def _plan_fork_notice(
    session_id: str, items: list[dict[str, Any]]
) -> tuple[list[WarningMessage], list[NextAction]]:
    """Explain edits whose segments came back under new ids.

    A new id in another speech-plan revision is the segment's copy in an edit
    copy of the plan. A new id in the same revision replaces a segment that an
    earlier revision still lists. Without the previous revision the first is
    assumed, since it is the one that changes what an agent should do next.
    """

    renamed = [item for item in items if item.get("previous_segment_id")]
    replaced = sum(
        1
        for item in renamed
        if item.get("previous_plan_revision_id")
        and item["previous_plan_revision_id"] == item.get("plan_revision_id")
    )
    forked = len(renamed) - replaced
    warnings: list[WarningMessage] = []
    actions: list[NextAction] = []
    if forked:
        warnings.append(
            WarningMessage(
                code="speech_plan_revision_forked",
                message=(
                    f"{forked} edited segment(s) were copied into a new speech-plan revision, "
                    "because the previous revision was reviewed or used by a generation run, and "
                    "now have new ids (previous_segment_id names the old one). Runs already "
                    "started on the previous revision keep its text. To voice the edits, give the "
                    "new ids to pandrator_regenerate_segments."
                ),
            )
        )
        actions.append(
            NextAction(
                tool="pandrator_list_generation_runs",
                arguments={"session_id": session_id, "limit": 5},
                reason="See which runs still use the previous speech-plan revision.",
            )
        )
    if replaced:
        warnings.append(
            WarningMessage(
                code="speech_plan_segment_replaced",
                message=(
                    f"{replaced} edited segment(s) now have new ids (previous_segment_id "
                    "names the old one): an earlier speech-plan revision still lists the old "
                    "segments, so the edit was written to new ones. The speech-plan revision "
                    "is unchanged."
                ),
            )
        )
    return warnings, actions


_SHORT_OPERATION_KEYS = frozenset({"action", "batch", "target_revision_id"})
#: What a found passage is edited with. Its text is whole: an edit replaces all of it.
_FOUND_FIELDS = ("id", "ordinal", "revision", "text", "optimized_text", "status", "removed")


def list_generation_segments(
    runtime: McpRuntime,
    arguments: ListGenerationSegmentsInput,
) -> dict[str, Any]:
    application = runtime.require_application()
    options: dict[str, Any] = {}
    for key in (
        "plan_revision_id",
        "fields",
        "segment_ids",
        "end_ordinal",
        "around_ordinal",
        "source_cue_id",
    ):
        value = getattr(arguments, key)
        if value is not None:
            options[key] = value
    if arguments.view != "full":
        options["view"] = arguments.view
    if arguments.doubtful_only:
        options["doubtful_only"] = True
    if arguments.operation == "full":
        options["operation"] = "full"
    if arguments.around_ordinal is not None or arguments.source_cue_id is not None:
        options["radius"] = arguments.radius
    if arguments.search is not None:
        for key in ("search", "match_case", "whole_word", "text_field"):
            options[key] = getattr(arguments, key)
        if arguments.view == "compact":
            options.setdefault("fields", list(_FOUND_FIELDS))
    payload = application.list_generation_segments(
        arguments.session_id,
        cursor=arguments.cursor,
        limit=arguments.limit,
        generation_run_id=arguments.generation_run_id,
        audio_version_side=arguments.audio_version_side,
        **options,
    )
    items = payload.get("items") or []
    if arguments.search is not None and arguments.view == "compact":
        return _found_passages(arguments, payload)
    operation = dict(payload.get("operation_json") or {})
    if arguments.view != "full" and arguments.operation != "full":
        # The short views keep only these keys; the omitted list names every key
        # this output leaves out, the server's and the projection's.
        kept = {key: value for key, value in operation.items() if key in _SHORT_OPERATION_KEYS}
        omitted = set(operation) - set(kept)
        operation = kept
    else:
        omitted = set()
    omitted.update(payload.get("operation_json_omitted") or [])
    return {
        "schema_version": "1",
        "session_id": arguments.session_id,
        "items": [
            (
                _segment_projection(item)
                if arguments.view == "full" and arguments.fields is None
                else item
            )
            for item in items
            if isinstance(item, dict)
        ],
        "view": arguments.view,
        "audio_version_side": arguments.audio_version_side,
        "fields": payload.get("fields"),
        "active_plan_revision_id": payload.get("active_plan_revision_id"),
        "is_active_revision": payload.get("is_active_revision"),
        "next_cursor": payload.get("next_cursor"),
        "total": payload.get("total"),
        "plan_revision_id": payload.get("plan_revision_id"),
        "plan_revision_number": payload.get("plan_revision_number"),
        "parent_revision_id": payload.get("parent_revision_id"),
        "operation_json": operation,
        "operation_json_omitted": sorted(omitted),
        "speech_block_settings": payload.get("speech_block_settings") or {},
    }


def _found_passages(
    arguments: ListGenerationSegmentsInput, payload: dict[str, Any]
) -> dict[str, Any]:
    """The passages with these words, and nothing about the plan around them."""
    result: dict[str, Any] = {
        "schema_version": "1",
        "session_id": arguments.session_id,
        "items": [
            {key: value for key, value in item.items() if value is not None}
            for item in payload.get("items") or []
            if isinstance(item, dict)
        ],
        "total": payload.get("total"),
        "next_cursor": payload.get("next_cursor"),
        "plan_revision_id": payload.get("plan_revision_id"),
    }
    if not payload.get("total"):
        result["hint"] = (
            "No block has these words in its text. The spoken form can differ, for example in "
            'numbers: try text_field="spoken", or fewer words.'
            if arguments.text_field == "text"
            else "No block has these words in its spoken form. Try the text, or fewer words."
        )
    return result


_SUMMARY_LINEAGE_LIMIT = 500
_SUMMARY_ID_LIST_LIMIT = 50


def _topology_receipt(receipt: dict[str, Any], view: str) -> dict[str, Any]:
    """Project one topology receipt so a large plan does not overflow the host.

    The full receipt maps every block of the plan to its new IDs. A summary keeps
    only the blocks whose mapping or text actually changed, names the counts it
    dropped, and preserves every reference a later tool call needs.
    """

    if view == "full":
        return receipt
    result: dict[str, Any] = {}
    omitted: list[str] = []
    if "changed_entries" in receipt:
        # The current server already sends only the entries that changed.
        for key, value in receipt.items():
            if key == "changed_entries" and isinstance(value, dict):
                result[key] = value
                result["changed_entry_count"] = receipt.get("changed_entry_count", len(value))
            elif key == "affected_segment_ids" and isinstance(value, list):
                result["affected_segment_count"] = len(value)
                if len(value) <= _SUMMARY_ID_LIST_LIMIT:
                    result[key] = value
                else:
                    omitted.append(key)
            else:
                result[key] = value
        result["view"] = "summary"
        result["omitted"] = omitted
        return result
    unchanged = {str(value) for value in receipt.get("unchanged_segment_ids") or []}
    if "unchanged_segment_ids" in receipt:
        omitted.append("unchanged_segment_ids")
    lineage = receipt.get("lineage")
    if isinstance(lineage, dict):
        kept: dict[str, list[str]] = {}
        unchanged_count = 0
        for source, targets in lineage.items():
            normalized = [str(target) for target in targets or []]
            # A block is unchanged when its copy carries the same ID, or when the
            # service reported that the copy reuses its take byte for byte.
            if normalized == [str(source)] or str(source) in unchanged:
                unchanged_count += 1
                continue
            if len(kept) < _SUMMARY_LINEAGE_LIMIT:
                kept[str(source)] = normalized
        result["lineage"] = kept
        result["unchanged_count"] = unchanged_count
        if len(kept) < len(lineage) - unchanged_count:
            result["lineage_truncated"] = len(lineage) - unchanged_count - len(kept)
    elif "lineage" in receipt:
        result["lineage"] = lineage
    for key, value in receipt.items():
        if key in {"lineage", "unchanged_segment_ids", "segment_ids", "saved_ids"}:
            continue
        if key == "affected_segment_ids" and isinstance(value, list):
            result["affected_segment_count"] = len(value)
            if len(value) <= _SUMMARY_ID_LIST_LIMIT:
                result[key] = value
            else:
                omitted.append(key)
            continue
        if key == "operation_json" and isinstance(value, dict):
            # The service stores the whole lineage in the operation as well.
            dropped = [name for name in ("mapping", "lineage") if name in value]
            result[key] = {name: item for name, item in value.items() if name not in dropped}
            if "mapping" in dropped:
                mapping = value["mapping"]
                result["operation_mapping_count"] = len(mapping) if isinstance(mapping, list) else 0
            omitted.extend(f"operation_json.{name}" for name in dropped)
            continue
        result[key] = value
    if "segment_ids" in receipt and isinstance(receipt["segment_ids"], list):
        result["segment_count"] = len(receipt["segment_ids"])
        omitted.append("segment_ids")
    if "saved_ids" in receipt and isinstance(receipt["saved_ids"], dict):
        result["saved_id_count"] = len(receipt["saved_ids"])
        omitted.append("saved_ids")
    result["view"] = "summary"
    result["omitted"] = omitted
    return result


def revise_speech_block_plan(
    runtime: McpRuntime,
    arguments: ReviseSpeechBlockPlanInput,
) -> ToolOutcome:
    application = runtime.require_application()
    result = application.revise_generation_plan_topology(
        arguments.session_id,
        expected_revision_id=arguments.expected_revision_id,
        action=arguments.action,
        segment_id=arguments.segment_id,
        cursor=arguments.cursor,
        text_layer=arguments.text_layer,
        left_segment_id=arguments.left_segment_id,
        right_segment_id=arguments.right_segment_id,
        target_revision_id=arguments.target_revision_id,
        **(
            {
                key: getattr(arguments, key)
                for key in ("segment_ids", "boundaries", "max_chars")
                if getattr(arguments, key) is not None
            }
        ),
        idempotency_key=arguments.idempotency_key,
        view=arguments.view,
    )
    return ToolOutcome(
        result=_topology_receipt(result, arguments.view),
        next_actions=[
            NextAction(
                tool="pandrator_list_generation_segments",
                arguments={
                    "session_id": arguments.session_id,
                    "plan_revision_id": result.get("plan_revision_id"),
                },
                reason="Inspect the new revision. A resegmentation draft must be adopted with restore against its unchanged base revision before generation.",
            )
        ],
    )


_REUSE_FIELDS = (
    "reusable_segment_count",
    "stale_segment_count",
    "settings_changed_segment_count",
    "generation_settings_changed_segment_count",
    "voice_reference_changed_segment_count",
    "performance_changed_segment_count",
    "not_generated_segment_count",
    "identity_unknown_segment_count",
    "audio_settings_stale_segment_count",
    "audio_identity_unknown_segment_count",
    "audio_reuse_checked",
    "reuse_basis",
)
# Pandrator before 0.22.2 does not count these on their own.
_NEWER_REUSE_FIELDS = ("pronunciation_changed_segment_count",)
# The summary already succeeded; these failures of the optional detail read only
# leave the active item unchecked. Access and authentication failures still raise.
_DEGRADABLE_DETAIL_CODES = frozenset(
    {
        "not_found",
        "application_response_timeout",
        "application_unavailable",
        "response_too_large",
    }
)
_INCOMPLETE_DETAIL_CODE = "revision_detail_incomplete"


def _with_active_reuse_counts(
    application: Any,
    session_id: str,
    payload: dict[str, Any],
    active_revision_id: Any,
) -> tuple[dict[str, Any], list[WarningMessage]]:
    """Fill the reuse counts of the one active revision from its own detail request.

    The summary read skips the audio identity pass; the detail read runs it for one
    revision only, so each request stays under the client timeout.
    """

    items = payload.get("items")
    if not isinstance(active_revision_id, str) or not active_revision_id:
        return payload, []
    if not isinstance(items, list) or not any(
        isinstance(item, dict) and item.get("id") == active_revision_id for item in items
    ):
        return payload, []
    try:
        detail = application.get_speech_plan_revision(session_id, active_revision_id)
    except PandratorMcpError as error:
        if error.code not in _DEGRADABLE_DETAIL_CODES:
            raise
        return payload, [
            WarningMessage(
                code=error.code,
                message=(
                    "Reuse counts for the active speech-plan revision could not be loaded "
                    f"({error.code}: {error}); the summary is returned without them."
                ),
            )
        ]
    revision = detail.get("revision") if isinstance(detail, dict) else None
    if not isinstance(revision, dict) or not all(key in revision for key in _REUSE_FIELDS):
        # Merge the whole reuse block or none, so a partial answer never marks
        # the active item checked with counts it did not return.
        return payload, [
            WarningMessage(
                code=_INCOMPLETE_DETAIL_CODE,
                message=(
                    "The active speech-plan revision's detail did not include its reuse "
                    "counts; the summary is returned without them."
                ),
            )
        ]
    counts = {
        key: revision[key] for key in (*_REUSE_FIELDS, *_NEWER_REUSE_FIELDS) if key in revision
    }
    merged = [
        {**item, **counts}
        if isinstance(item, dict) and item.get("id") == active_revision_id
        else item
        for item in items
    ]
    return {**payload, "items": merged}, []


def speech_plan_status(runtime: McpRuntime, arguments: SpeechPlanStatusInput) -> ToolOutcome:
    application = runtime.require_application()
    payload = application.get_speech_plan_status(arguments.session_id, summary=True)
    payload, warnings = _with_active_reuse_counts(
        application, arguments.session_id, payload, payload.get("active_revision_id")
    )
    return ToolOutcome(result={"schema_version": "1", **payload}, warnings=warnings)


def prepare_speech_plan(runtime: McpRuntime, arguments: PrepareSpeechPlanInput) -> ToolOutcome:
    result = runtime.require_application().prepare_speech_plan(
        arguments.session_id,
        expected_revision=arguments.expected_revision,
        expected_plan_revision_id=arguments.expected_plan_revision_id,
        source_artifact_id=arguments.source_artifact_id,
        idempotency_key=arguments.idempotency_key,
    )
    return ToolOutcome(
        result={"schema_version": "1", **result},
        next_actions=[speech_plan_review(arguments.session_id, result.get("selected_revision_id"))],
    )


def review_speech_plan(runtime: McpRuntime, arguments: ReviewSpeechPlanInput) -> ToolOutcome:
    result = runtime.require_application().review_speech_plan(
        arguments.session_id,
        revision_id=arguments.revision_id,
        content_signature=arguments.content_signature,
        idempotency_key=arguments.idempotency_key,
    )
    return ToolOutcome(result={"schema_version": "1", **result})


def list_speech_plan_revisions(
    runtime: McpRuntime, arguments: ListSpeechPlanRevisionsInput
) -> ToolOutcome:
    application = runtime.require_application()
    payload = application.list_speech_plan_revisions(
        arguments.session_id,
        limit=arguments.limit,
        before_revision_number=arguments.before_revision_number,
        summary=True,
    )
    payload, warnings = _with_active_reuse_counts(
        application, arguments.session_id, payload, payload.get("active_revision_id")
    )
    return ToolOutcome(
        result={"schema_version": "1", "session_id": arguments.session_id, **payload},
        warnings=warnings,
    )


def revise_speech_block_plan_batch(
    runtime: McpRuntime, arguments: ReviseSpeechBlockPlanBatchInput
) -> ToolOutcome:
    operations = [operation.model_dump(exclude_none=True) for operation in arguments.operations]
    try:
        result = runtime.require_application().revise_generation_plan_topology_batch(
            arguments.session_id,
            expected_revision_id=arguments.expected_revision_id,
            operations=operations,
            idempotency_key=arguments.idempotency_key,
            view=arguments.view,
        )
    except PandratorMcpError as error:
        if error.code != "application_response_timeout":
            raise
        error.next_actions = [
            NextAction(
                tool="pandrator_get_speech_plan_status",
                arguments={"session_id": arguments.session_id},
                reason="Inspect the active speech-plan revision after the request timed out.",
            ),
            NextAction(
                tool="pandrator_revise_speech_block_plan_batch",
                arguments=arguments.model_dump(mode="json", exclude_unset=True),
                reason="Replay the original topology batch only with the same expected revision and idempotency key.",
            ),
        ]
        raise
    return ToolOutcome(
        result=_topology_receipt(result, arguments.view),
        next_actions=[
            NextAction(
                tool="pandrator_list_generation_segments",
                arguments={
                    "session_id": arguments.session_id,
                    "plan_revision_id": result.get("plan_revision_id"),
                    "view": "compact",
                },
                reason=(
                    "Review the final revision. The receipt names the changed blocks and the "
                    'labelled result references; use view="full" for every block mapping.'
                ),
            )
        ],
    )


def generate_speech_plan(runtime: McpRuntime, arguments: GenerateSpeechPlanInput) -> ToolOutcome:
    application = runtime.require_application()
    start_arguments: dict[str, Any] = {
        "speech_plan_revision_id": arguments.speech_plan_revision_id,
        "stale_only": arguments.stale_only,
        "missing_only": arguments.missing_only,
        "idempotency_key": arguments.idempotency_key,
        "view": arguments.view,
        "settings_source": arguments.settings_source,
        "settings_source_run_id": arguments.settings_source_run_id,
    }
    if arguments.admission:
        start_arguments["admission"] = True
    if arguments.allow_without_speaker_plan:
        start_arguments["allow_without_speaker_plan"] = True
    try:
        result = application.start_generation_run(arguments.session_id, **start_arguments)
    except PandratorMcpError as error:
        if error.code != "application_response_timeout":
            raise
        _generation_timeout_actions(error, arguments, tool="pandrator_generate_speech_plan")
        raise
    work_id = result.get("job_id") or result.get("id")
    if arguments.admission:
        next_actions = (
            [_generation_operation_action(work_id)] if isinstance(work_id, str) and work_id else []
        )
    elif result.get("job_id"):
        next_actions = [follow_work(str(result["job_id"]))]
    else:
        next_actions = [
            NextAction(
                tool="pandrator_list_generation_segments",
                arguments={
                    "session_id": arguments.session_id,
                    "plan_revision_id": arguments.speech_plan_revision_id,
                    "view": "compact",
                },
                reason="Review synthesis progress for the pinned speech-plan revision before assembling its output.",
            )
        ]
    return ToolOutcome(
        result={
            "schema_version": "1",
            "session_id": arguments.session_id,
            **result,
            "generation_operation_id": work_id,
        },
        work=application_work_reference(result),
        next_actions=next_actions,
    )


def update_generation_segment(
    runtime: McpRuntime,
    arguments: UpdateGenerationSegmentInput,
) -> ToolOutcome:
    application = runtime.require_application()
    changes: dict[str, Any] = {}
    if arguments.text is not None:
        changes["text"] = arguments.text
    if arguments.optimized_text is not None:
        changes["optimized_text"] = arguments.optimized_text
    if arguments.removed is not None:
        changes["removed"] = arguments.removed
    if arguments.voice_id is not None:
        changes["voice_id"] = arguments.voice_id
    if arguments.voice is not None:
        changes["voice"] = arguments.voice
    if arguments.language is not None:
        changes["language"] = arguments.language
    if arguments.clear_voice_override:
        changes["voice"] = None
        changes["voice_id"] = None
    if arguments.silence_after_ms is not None:
        changes["silence_after_ms"] = arguments.silence_after_ms
    if arguments.clear_silence_after:
        changes["silence_after_ms"] = None

    result = application.update_generation_segment(
        arguments.segment_id,
        changes=changes,
        expected_revision=arguments.expected_revision,
        idempotency_key=arguments.idempotency_key,
    )
    safe_result = (
        _generation_segment_update_projection(result) if isinstance(result, dict) else result
    )
    warnings, fork_actions = _plan_fork_notice(
        arguments.session_id, [result] if isinstance(result, dict) else []
    )
    return ToolOutcome(
        result=safe_result,
        warnings=warnings,
        next_actions=[
            *after_an_edit(arguments.session_id, [safe_result]),
            *fork_actions,
        ],
    )


def _batch_changes(changes: GenerationSegmentBatchChangesInput) -> dict[str, Any]:
    """The API's changes for one batch item: the clear flag becomes a null pause."""
    result = changes.model_dump(mode="json", exclude_unset=True)
    if result.pop("clear_silence_after", False):
        result["silence_after_ms"] = None
    return result


def update_generation_segments(
    runtime: McpRuntime,
    arguments: UpdateGenerationSegmentsInput,
) -> ToolOutcome:
    updates = [
        {
            "id": item.id,
            "revision": item.revision,
            "changes": _batch_changes(item.changes),
        }
        for item in arguments.updates
    ]
    payload = runtime.require_application().update_generation_segments(
        arguments.session_id,
        updates=updates,
        idempotency_key=arguments.idempotency_key,
    )
    result: dict[str, Any] = {
        "schema_version": "1",
        "session_id": arguments.session_id,
        "items": [
            _generation_segment_update_projection(item)
            for item in (payload.get("items") or [])[:100]
            if isinstance(item, dict)
        ]
        if isinstance(payload, dict)
        else [],
    }
    if isinstance(payload, dict):
        for key, value in payload.items():
            if key == "items":
                continue
            if (
                isinstance(key, str)
                and ("revision" in key.casefold() or key in {"count", "updated_count"})
                and isinstance(value, (str, int, float, bool))
            ):
                result[key] = value
    # The receipts above drop the plan revisions the notice is decided from.
    edited = (payload.get("items") or []) if isinstance(payload, dict) else []
    warnings, fork_actions = _plan_fork_notice(
        arguments.session_id, [item for item in edited if isinstance(item, dict)]
    )
    return ToolOutcome(
        result=result,
        warnings=warnings,
        next_actions=[
            *after_an_edit(arguments.session_id, result["items"]),
            *fork_actions,
        ],
    )


def select_take(
    runtime: McpRuntime,
    arguments: SelectTakeInput,
) -> ToolOutcome:
    application = runtime.require_application()
    result = application.select_generation_take(
        arguments.segment_id,
        arguments.take_id,
        expected_revision=arguments.expected_revision,
        idempotency_key=arguments.idempotency_key,
    )
    safe_result = (
        {key: result[key] for key in ("id", "revision", "active_take_id") if key in result}
        if isinstance(result, dict)
        else result
    )
    return ToolOutcome(result=safe_result)


def regenerate_segments(
    runtime: McpRuntime,
    arguments: RegenerateSegmentsInput,
) -> ToolOutcome:
    application = runtime.require_application()
    start_arguments: dict[str, Any] = {
        "segment_ids": arguments.segment_ids,
        "generation_run_id": arguments.generation_run_id,
        "settings_source": arguments.settings_source,
        "settings_source_run_id": arguments.settings_source_run_id,
        "operation": "regenerate",
        "idempotency_key": arguments.idempotency_key,
    }
    if arguments.admission:
        start_arguments["admission"] = True
    if arguments.allow_without_speaker_plan:
        start_arguments["allow_without_speaker_plan"] = True
    try:
        result = application.start_generation_run(arguments.session_id, **start_arguments)
    except PandratorMcpError as error:
        if error.code != "application_response_timeout":
            raise
        _generation_timeout_actions(error, arguments, tool="pandrator_regenerate_segments")
        raise
    work = (
        application_work_reference(result)
        if isinstance(result, dict) and (result.get("id") or result.get("work_id"))
        else None
    )
    if arguments.admission:
        result_data = {"schema_version": "1", "session_id": arguments.session_id, **result}
        result_data["segment_count"] = len(arguments.segment_ids)
        work_id = result.get("job_id") or result.get("id")
        result_data["generation_operation_id"] = work_id
        next_actions = (
            [_generation_operation_action(work_id)] if isinstance(work_id, str) and work_id else []
        )
        return ToolOutcome(result=result_data, work=work, next_actions=next_actions)
    return ToolOutcome(
        result={
            "schema_version": "1",
            "session_id": arguments.session_id,
            "run_id": (
                result.get("run_id") or result.get("id") if isinstance(result, dict) else None
            ),
            "segment_count": len(arguments.segment_ids),
            "status": "queued",
            # A replayed run from another plan revision imposes its frozen TTS
            # settings; the diff names what that changes against today's.
            "settings_source_diff": (
                dict(result.get("settings_source_diff") or {}) if isinstance(result, dict) else {}
            ),
        },
        work=work,
        next_actions=[
            follow_work(str(result["job_id"]))
            if isinstance(result, dict) and result.get("job_id")
            else NextAction(
                tool="pandrator_list_generation_segments",
                arguments={"session_id": arguments.session_id},
                reason="Monitor segment synthesis progress and generated takes.",
            )
        ],
    )


def repair_generation_timing(
    runtime: McpRuntime,
    arguments: RepairGenerationTimingInput,
) -> ToolOutcome:
    """List repair candidates, or queue the repair a caller has reviewed."""

    application = runtime.require_application()
    if arguments.preview:
        payload = application.repair_generation_timing(
            arguments.generation_run_id,
            preview=True,
            idempotency_key=arguments.idempotency_key,
        )
        job_id = payload.get("job_id") if isinstance(payload, dict) else None
        work = application_work_reference(payload) if job_id else None
        return ToolOutcome(
            result={
                "schema_version": "1",
                "preview": True,
                "generation_run_id": payload.get("generation_run_id")
                or arguments.generation_run_id,
                "session_id": payload.get("session_id"),
                "job_id": job_id,
                "status": payload.get("status"),
                "reused_job": payload.get("reused_job"),
            },
            work=work,
            next_actions=(
                [
                    follow_work(
                        job_id,
                        reason=(
                            "Poll the preview job; its result lists the candidate "
                            "blocks and the estimated synthesis calls."
                        ),
                    )
                ]
                if job_id
                else []
            ),
        )
    payload = application.repair_generation_timing(
        arguments.generation_run_id,
        preview=False,
        idempotency_key=arguments.idempotency_key,
    )
    work = (
        application_work_reference(payload)
        if isinstance(payload, dict) and (payload.get("job_id") or payload.get("id"))
        else None
    )
    return ToolOutcome(
        result={
            "schema_version": "1",
            "generation_run_id": payload.get("generation_run_id") or arguments.generation_run_id,
            "session_id": payload.get("session_id"),
            "job_id": payload.get("job_id"),
            "status": payload.get("status"),
            "reused_job": payload.get("reused_job"),
        },
        work=work,
        next_actions=(
            [
                follow_work(
                    str(payload["job_id"]),
                    reason="Poll the durable repair job, then read its run summary.",
                )
            ]
            if payload.get("job_id")
            else []
        ),
    )


def assemble_generation_run(
    runtime: McpRuntime,
    arguments: AssembleGenerationRunInput,
) -> ToolOutcome:
    application = runtime.require_application()
    result = application.create_output_assembly(
        arguments.session_id,
        generation_run_id=arguments.generation_run_id,
        idempotency_key=arguments.idempotency_key,
        audio_version_side=arguments.audio_version_side,
    )
    work = (
        application_work_reference(result)
        if isinstance(result, dict) and (result.get("id") or result.get("work_id"))
        else None
    )
    return ToolOutcome(
        result={
            "schema_version": "1",
            "session_id": arguments.session_id,
            "assembly_id": result.get("id") if isinstance(result, dict) else None,
            "audio_version_side": arguments.audio_version_side,
            "status": "queued",
        },
        work=work,
        next_actions=[
            NextAction(
                tool="pandrator_list_artifacts",
                arguments={"session_id": arguments.session_id},
                reason="Inspect the newly assembled output artifacts once completed.",
            )
        ],
    )


def adopt_subtitle_source(runtime: McpRuntime, arguments: AdoptSubtitleSourceInput) -> ToolOutcome:
    result = runtime.require_application().adopt_subtitle_source(
        arguments.session_id,
        source_asset_id=arguments.source_asset_id,
        expected_revision=arguments.expected_revision,
        idempotency_key=arguments.idempotency_key,
    )
    return ToolOutcome(
        result={"session_id": arguments.session_id, **result},
        next_actions=[
            NextAction(
                tool="pandrator_get_session",
                arguments={"session_id": arguments.session_id},
                reason="The existing managed subtitles now have a timed revision; inspect readiness before planning correction or translation.",
            )
        ],
    )
