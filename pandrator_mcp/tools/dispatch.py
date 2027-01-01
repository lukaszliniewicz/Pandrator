"""Passive pull, lease, and submit handlers for subtitle dispatch runs."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from ..briefly import known
from ..compact_packets import compact_manifest_packet
from ..context import McpRuntime
from ..errors import NextAction
from ..next_steps import (
    A_KEY_FOR_EACH_WORKER,
    IF_THE_MANIFEST_IS_KNOWN,
    after_claim,
    finish_run,
    submit_batch,
    what_is_next,
)
from ..results import ToolOutcome
from ..schemas import (
    ClaimDispatchBatchInput,
    CreateDispatchRunInput,
    GetDispatchRunInput,
    InspectDispatchSplitBoundariesInput,
    ListDispatchRunsInput,
    ReleaseDispatchBatchInput,
    RenewDispatchBatchInput,
    SubmitDispatchBatchInput,
)
from ..schemas.common import WarningMessage

_RUN_METADATA_KEYS = (
    "id",
    "run_id",
    "session_id",
    "kind",
    "output_role",
    "status",
    "state",
    "source_artifact_id",
    "source_revision_id",
    "source_content_hash",
    "source_language",
    "target_language",
    "execution_mode",
    "max_parallel_batches",
    "char_limit",
    "max_segments_per_batch",
    "no_remove_subtitles",
    "correction_style",
    "context_before",
    "context_after",
    "timing_context_mode",
    "substantial_gap_ms",
    "batch_count",
    "total_batches",
    "completed_batch_count",
    "accepted_batch_count",
    "remaining_batch_count",
    "total_segments",
    "processed_segments",
    "created_at",
    "updated_at",
    "completed_at",
    "finalized_at",
    "final_artifact_id",
    "output_artifact_id",
    "result_artifact_id",
    "artifact_id",
    "finalized",
    "finalization_status",
    "filler_check",
    "error_code",
    "error_message",
    "message",
)
_BATCH_METADATA_KEYS = (
    "id",
    "batch_id",
    "batch_ordinal",
    "status",
    "run_status",
    "batch_status",
    "state",
    "lease_expires_at",
    "accepted_at",
)
_LIST_METADATA_KEYS = (
    "total",
    "has_more",
    "next_cursor",
    "next_before",
)
_CLAIM_KEYS = (
    "schema_version",
    "run_id",
    "batch_id",
    "batch_ordinal",
    "status",
    "lease_token",
    "lease_expires_at",
    "task",
    "batch",
    "delegation",
)
_COMPACT_MANIFEST_KEYS = (
    "instructions",
    "result_contract",
    "quality_policy",
    "kind",
    "output_role",
    "source_language",
    "target_language",
    "no_remove_subtitles",
    "correction_style",
    "timing_context_mode",
    "substantial_gap_ms",
)
_TASK_KEYS = (
    "session_id",
    "kind",
    "output_role",
    "source_artifact_id",
    "source_content_hash",
    "source_language",
    "target_language",
    "instructions",
    "result_contract",
    "no_remove_subtitles",
    "correction_style",
    "known_speakers",
    "glossary",
    "timing_context_mode",
    "substantial_gap_ms",
    "quality_policy",
)
_COMPACT_TASK_KEYS = tuple(key for key in _TASK_KEYS if key not in _COMPACT_MANIFEST_KEYS)
_DELEGATION_KEYS = (
    "execution_mode",
    "max_parallel_batches",
    "wave_number",
    "wave_batch_count",
)
_CONTEXT_CAPSULE_KEYS = (
    "overview",
    "terminology",
    "entities",
    "style_rules",
    "decisions",
    "notes",
)
_CLAIMED_BATCH_KEYS = (
    "id_namespace",
    "source_revision_id",
    "cue_count",
    "valid_cue_ids",
)
_CUE_KEYS = (
    "cue_id",
    "evidence_cue_ids",
    "text",
    "speaker",
    "turn_id",
    "timing_basis",
)
_BOUNDARY_CUE_KEYS = ("text", "speaker")
_TIMING_KEYS = (
    "start_ms",
    "end_ms",
    "gap_from_previous_ms",
    "overlap_with_previous_ms",
    "timing_basis",
)
_COMPACT_CUE_COLUMNS = (
    "cue_id",
    "evidence_cue_ids",
    "text",
    "speaker",
    "turn_index",
    "start_ms",
    "end_ms",
    "gap_from_previous_ms",
    "overlap_with_previous_ms",
    "timing_basis",
)
_LEASE_KEYS = (
    "batch_id",
    "run_id",
    "lease_token",
    "lease_expires_at",
    "expires_at",
    "expiry",
    "status",
    "state",
    "released",
    "renewed",
    "message",
)
_SUBMIT_KEYS = (
    "batch_id",
    "run_id",
    "output_role",
    "status",
    "state",
    "run_status",
    "accepted",
    "rejected",
    "validation_errors",
    "errors",
    "reason",
    "message",
    "remaining_batches",
    "completed_batches",
    "completed_batch_count",
    "total_batches",
    "batch_count",
    "next_batch_id",
    "result_artifact_id",
    "result_revision_id",
    "final_artifact_id",
    "output_artifact_id",
    "finalized",
    "finalization_status",
    "filler_check",
    "error_code",
    "error_message",
)
_SAFE_ACTION_ID = re.compile(r"[^A-Za-z0-9._:-]")


def _project_fields(
    payload: dict[str, Any],
    keys: tuple[str, ...],
) -> dict[str, Any]:
    return {key: payload[key] for key in keys if key in payload}


def _metadata(payload: dict[str, Any]) -> dict[str, Any]:
    """Project a run response without instructions, glossary, or batch text."""

    result: dict[str, Any] = {"schema_version": "1"}
    result.update(_project_fields(payload, _RUN_METADATA_KEYS))
    batches = payload.get("batches")
    if isinstance(batches, list):
        result["batches"] = [
            _project_fields(item, _BATCH_METADATA_KEYS)
            for item in batches[:500]
            if isinstance(item, dict)
        ]
    return result


def _list_metadata(payload: dict[str, Any]) -> dict[str, Any]:
    items = payload.get("items")
    result: dict[str, Any] = {
        "schema_version": "1",
        "items": [_metadata(item) for item in items[:100] if isinstance(item, dict)]
        if isinstance(items, list)
        else [],
    }
    result.update(_project_fields(payload, _LIST_METADATA_KEYS))
    return result


def _claim(payload: dict[str, Any]) -> dict[str, Any]:
    """Project the exact canonical claim packet and nothing else."""

    result: dict[str, Any] = {"schema_version": "1"}
    for key in _CLAIM_KEYS:
        if key not in payload or key in {"task", "batch", "delegation"}:
            continue
        result[key] = payload[key]
    task = payload.get("task")
    if isinstance(task, dict):
        result["task"] = _project_fields(task, _TASK_KEYS)
    batch = payload.get("batch")
    if isinstance(batch, dict):
        projected_batch = _project_fields(batch, _CLAIMED_BATCH_KEYS)
        cues = batch.get("cues")
        if isinstance(cues, list):
            projected_cues: list[dict[str, Any]] = []
            for cue in cues[:500]:
                if not isinstance(cue, dict):
                    continue
                projected_cue = _project_fields(cue, _CUE_KEYS)
                timing = cue.get("timing")
                if isinstance(timing, dict):
                    projected_cue["timing"] = _project_fields(timing, _TIMING_KEYS)
                projected_cues.append(projected_cue)
            projected_batch["cues"] = projected_cues
        context = batch.get("context")
        if isinstance(context, dict):
            projected_context: dict[str, list[dict[str, Any]]] = {}
            for context_key in (
                "previous_output",
                "previous_source",
                "following_source",
            ):
                values = context.get(context_key)
                projected_context[context_key] = (
                    [
                        _project_fields(item, _BOUNDARY_CUE_KEYS)
                        for item in values[:20]
                        if isinstance(item, dict)
                    ]
                    if isinstance(values, list)
                    else []
                )
            projected_batch["context"] = projected_context
        result["batch"] = projected_batch
    delegation = payload.get("delegation")
    if isinstance(delegation, dict):
        projected_delegation = _project_fields(delegation, _DELEGATION_KEYS)
        capsule = delegation.get("context_capsule")
        if isinstance(capsule, dict):
            projected_delegation["context_capsule"] = _project_fields(
                capsule,
                _CONTEXT_CAPSULE_KEYS,
            )
        result["delegation"] = projected_delegation
    return result


def _turn_table(cues: list[dict[str, Any]]) -> tuple[list[Any], list[int | None]]:
    turns: list[Any] = []
    indexes: dict[str, int] = {}
    cue_indexes: list[int | None] = []
    for cue in cues:
        turn_id = cue.get("turn_id")
        if turn_id is None:
            cue_indexes.append(None)
            continue
        key = json.dumps(
            turn_id,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        if key not in indexes:
            indexes[key] = len(turns)
            turns.append(turn_id)
        cue_indexes.append(indexes[key])
    return turns, cue_indexes


#: The task speaks of the full form of a batch. What the compact form looks like instead.
_COMPACT_WORDING = (
    ("submit results only for `batch.cues`", "submit results only for `batch.cue_rows`"),
    ("The optional `speaker` and `timing` objects are", "The optional `speaker` and the times are"),
    ("`timing.overlap_with_previous_ms`", "`overlap_with_previous_ms`"),
    (
        "Each cue's optional `timing` object contains `start_ms`, `end_ms`, and its gap from "
        "or overlap with the preceding cue.",
        "`start_ms`, `end_ms`, `gap_from_previous_ms` and `overlap_with_previous_ms` place "
        "each cue in time.",
    ),
    ("same source `turn_id`", "same `turn_index`"),
    ("preserved turn_id boundaries", "different `turn_index` values"),
    (
        "You will receive an array of subtitle cues in JSON format. Each cue has a stable "
        "`cue_id` and a `text` field.",
        "Each cue is a row of `batch.cue_rows`.",
    ),
)
_COMPACT_FORM = (
    "`batch.cue_columns` names the values of each row of `batch.cue_rows` in order. A column "
    "that is not there is empty in the whole batch; without `evidence_cue_ids`, use the `cue_id`.\n"
)


def _compact_quality(policy: dict[str, Any]) -> dict[str, Any]:
    """The ways to hear a passage again that work now; the others by name.

    ``pandrator_get_subtitle_evidence_routes`` says what those need.
    """

    catalog = policy.get("route_catalog")
    if not isinstance(catalog, list):
        return policy
    routes = [route for route in catalog if isinstance(route, dict)]
    waiting = [route.get("route") for route in routes if route.get("ready") is False]
    usable = [
        known(
            {
                key: value
                for key, value in route.items()
                if key not in {"supported_languages", "languages"}
            }
        )
        for route in routes
        if route.get("ready") is not False
    ]
    # The names of the usable ones stand in the catalogue as well.
    unneeded = {"available_routes"}
    if not policy.get("audio_witness_models"):
        unneeded.add("audio_witness_policy")
    rest = {key: value for key, value in policy.items() if key not in unneeded}
    return known(
        {**rest, "route_catalog": usable, "routes_not_ready": waiting}
        | {key: policy[key] for key in ("deletion_allowed",) if key in policy}
    )


def _compact_claim(
    projected: dict[str, Any],
    *,
    known_manifest_hash: str | None,
) -> dict[str, Any]:
    """Encode the canonical claim projection in the versioned compact form."""

    task = projected.get("task")
    manifest = _project_fields(task, _COMPACT_MANIFEST_KEYS) if isinstance(task, dict) else {}
    quality_policy = manifest.get("quality_policy")
    if isinstance(quality_policy, dict):
        manifest["quality_policy"] = _compact_quality(quality_policy)
    if isinstance(manifest.get("instructions"), str):
        instructions = manifest["instructions"]
        for full, compact in _COMPACT_WORDING:
            instructions = instructions.replace(full, compact)
        manifest["instructions"] = _COMPACT_FORM + instructions
    if manifest.get("kind") == "translation" and manifest.get("instructions"):
        # Every point of it is in the instructions; the correction's names more fields.
        manifest.pop("result_contract", None)
        manifest.pop("correction_style", None)
    manifest = {key: value for key, value in manifest.items() if value is not None}
    result = compact_manifest_packet(projected, manifest, known_manifest_hash=known_manifest_hash)
    if isinstance(task, dict):
        result["task"] = _project_fields(task, _COMPACT_TASK_KEYS)
        # What it is checked against stays with the server.
        result["task"].pop("source_content_hash", None)
    if isinstance(projected.get("delegation"), dict):
        delegation = dict(projected["delegation"])
        if isinstance(delegation.get("context_capsule"), dict):
            delegation["context_capsule"] = known(delegation["context_capsule"])
        result["delegation"] = known(delegation)

    batch = projected.get("batch")
    if isinstance(batch, dict):
        compact_batch = dict(batch)
        cues = batch.get("cues")
        if isinstance(cues, list):
            turns, turn_indexes = _turn_table(cues)
            rows: list[list[Any]] = []
            for cue, turn_index in zip(cues, turn_indexes, strict=True):
                timing = cue.get("timing")
                timing = timing if isinstance(timing, dict) else {}
                rows.append(
                    [
                        cue.get("cue_id"),
                        cue.get("evidence_cue_ids"),
                        cue.get("text"),
                        cue.get("speaker"),
                        turn_index,
                        timing.get("start_ms"),
                        timing.get("end_ms"),
                        timing.get("gap_from_previous_ms"),
                        timing.get("overlap_with_previous_ms"),
                        (
                            cue.get("timing_basis")
                            if cue.get("timing_basis") is not None
                            else timing.get("timing_basis")
                        ),
                    ]
                )
            own = _COMPACT_CUE_COLUMNS.index("evidence_cue_ids")
            if all(row[own] in (None, [], [row[0]]) for row in rows):
                for row in rows:
                    row[own] = None
            columns = [
                index
                for index, name in enumerate(_COMPACT_CUE_COLUMNS)
                if name in {"cue_id", "text"} or any(row[index] is not None for row in rows)
            ]
            for key in ("cues", "valid_cue_ids"):
                compact_batch.pop(key, None)
            compact_batch["cue_columns"] = [_COMPACT_CUE_COLUMNS[index] for index in columns]
            compact_batch["cue_rows"] = [[row[index] for index in columns] for row in rows]
            if turns:
                compact_batch["turns"] = turns
        if isinstance(compact_batch.get("context"), dict):
            compact_batch["context"] = known(compact_batch["context"])
        result["batch"] = compact_batch
    return result


def _lease(payload: dict[str, Any]) -> dict[str, Any]:
    result = {"schema_version": "1"}
    result.update(_project_fields(payload, _LEASE_KEYS))
    return result


def _submission(payload: dict[str, Any]) -> dict[str, Any]:
    result = {"schema_version": "1"}
    result.update(_project_fields(payload, _SUBMIT_KEYS))
    return result


def _native_submit_result(result: Any) -> dict[str, Any] | None:
    if result is None:
        return None
    if result.kind == "correction":
        grouped_fields = {"edits", "deletes", "merges", "splits"}
        grouped = bool(grouped_fields.intersection(result.model_fields_set))
        operations: list[dict[str, Any]] = []
        if grouped:
            for edit in result.edits:
                operation: dict[str, Any] = {
                    "action": "edit",
                    "cue_ids": [edit.cue_id],
                    "texts": [edit.text],
                    "starts_new_turn": edit.starts_new_turn,
                }
                if edit.speaker is not None:
                    operation["speakers"] = [edit.speaker]
                operations.append(operation)
            operations.extend(
                {"action": "delete", "cue_ids": [cue_id]} for cue_id in result.deletes
            )
            for merge in result.merges:
                operation = merge.model_dump(mode="json")
                operation["action"] = "merge"
                operations.append(operation)
            for split in result.splits:
                operation = split.model_dump(mode="json")
                operation["action"] = "split"
                operation["cue_ids"] = [operation.pop("cue_id")]
                operations.append(operation)
        else:
            operations = [operation.model_dump(mode="json") for operation in result.operations]
        native = {
            "kind": "correction",
            "operations": operations,
            "uncertainties": [
                uncertainty.model_dump(mode="json") for uncertainty in result.uncertainties
            ],
        }
        submission = (
            type(result)
            .model_validate(native)
            .model_dump(
                mode="json",
                include={"kind", "operations", "uncertainties"},
            )
        )
        for operation in submission["operations"]:
            # A Pandrator older than this field refuses it.
            if not operation["new_turn_boundary_ids"]:
                del operation["new_turn_boundary_ids"]
        return submission
    if result.kind == "translation":
        translations = (
            [item.model_dump(mode="json") for item in result.translations]
            if result.translations is not None
            else [item.model_dump(mode="json") for item in result.items]
        )
        native = {
            "kind": "translation",
            "translations": translations,
            "glossary_updates": result.glossary_updates,
        }
        return (
            type(result)
            .model_validate(native)
            .model_dump(
                mode="json",
                exclude={"items"},
            )
        )
    return result.model_dump(mode="json")


def _run_id(payload: dict[str, Any], fallback: str | None = None) -> str:
    value = payload.get("run_id") or payload.get("id") or fallback or ""
    return str(value).strip()


def _action_key(prefix: str, identifier: str) -> str:
    safe = _SAFE_ACTION_ID.sub("-", identifier).strip("-") or "run"
    return f"dispatch-{prefix}:{safe}"


def _claim_next_action(
    run_id: str,
    *,
    sequence: str = "next",
    note: str = "",
) -> NextAction:
    return NextAction(
        tool="pandrator_claim_dispatch_batch",
        arguments={
            "run_id": run_id,
            "kind": "subtitles",
            "lease_seconds": 900,
            "idempotency_key": _action_key(f"claim:{sequence}", run_id),
        },
        reason=(
            "Pull the next available batch. Keep its lease token scoped to "
            "the matching batch renew, release, or submit call." + (f" {note}" if note else "")
        ),
    )


def _get_next_action(run_id: str) -> NextAction:
    return NextAction(
        tool="pandrator_get_dispatch_run",
        arguments={"run_id": run_id, "kind": "subtitles"},
        reason="Inspect the completed run metadata and final artifact.",
    )


def _filler_action(payload: dict[str, Any]) -> NextAction | None:
    """Point to the passage patch tool when the declared policy left fillers."""

    check = payload.get("filler_check")
    if not isinstance(check, dict) or check.get("status") != "fillers_remaining":
        return None
    arguments: dict[str, Any] = {}
    if payload.get("session_id"):
        arguments["session_id"] = payload["session_id"]
    artifact_id = payload.get("result_artifact_id") or payload.get("final_artifact_id")
    if artifact_id:
        arguments["source_artifact_id"] = artifact_id
    arguments["dry_run"] = True
    count = check.get("count") or 0
    policy = check.get("policy") or "correction"
    return NextAction(
        tool="pandrator_patch_subtitle_passages",
        arguments=arguments,
        reason=(
            f"{count} filler token(s) remain in the finalised passages although the "
            f"{policy} correction policy removes them. Read the edit guards with "
            "pandrator_preview_subtitle_passages (artifact_id is this source_artifact_id), "
            "patch the listed passage_id values with dry_run first, then apply the same patch."
        ),
    )


def _status(payload: dict[str, Any]) -> str:
    value = payload.get("status") or payload.get("state") or ""
    return str(value).strip().lower().replace("-", "_")


def _is_completed(payload: dict[str, Any]) -> bool:
    state = (
        payload.get("run_status")
        if payload.get("run_status") is not None
        else payload.get("status") or payload.get("state")
    )
    return bool(payload.get("completed") or payload.get("finalized")) or str(
        state or ""
    ).strip().lower().replace("-", "_") in {
        "complete",
        "completed",
        "finalized",
        "finished",
    }


def _is_accepted(payload: dict[str, Any]) -> bool:
    return bool(payload.get("accepted")) or _status(payload) in {
        "accepted",
        "submitted",
        "completed",
    }


def create_dispatch_run(
    runtime: McpRuntime,
    arguments: CreateDispatchRunInput,
) -> ToolOutcome:
    result = runtime.require_application().create_dispatch_run(
        arguments.session_id,
        kind=arguments.kind,
        source_artifact_id=arguments.source_artifact_id,
        source_language=arguments.source_language,
        target_language=arguments.target_language,
        instructions=arguments.instructions,
        char_limit=arguments.char_limit,
        max_segments_per_batch=arguments.max_segments_per_batch,
        no_remove_subtitles=arguments.no_remove_subtitles,
        correction_style=arguments.correction_style,
        context_before=arguments.context_before,
        context_after=arguments.context_after,
        timing_context_mode=arguments.timing_context_mode,
        substantial_gap_ms=arguments.substantial_gap_ms,
        glossary=arguments.glossary,
        execution_mode=arguments.execution_mode,
        max_parallel_batches=arguments.max_parallel_batches,
        context_capsule=arguments.context_capsule.model_dump(mode="json"),
        idempotency_key=arguments.idempotency_key,
    )
    run_id = _run_id(result)
    parallel = arguments.execution_mode == "parallel"
    next_actions = (
        [
            _claim_next_action(
                run_id,
                sequence="first",
                note=A_KEY_FOR_EACH_WORKER if parallel else "",
            )
        ]
        if run_id
        else []
    )
    warnings = [
        WarningMessage(code="source_on_pre_edit_timeline", message=str(item))
        for item in result.get("warnings") or []
        if str(item).strip()
    ]
    return ToolOutcome(
        result=_metadata(result),
        warnings=warnings,
        next_actions=next_actions,
    )


def list_dispatch_runs(
    runtime: McpRuntime,
    arguments: ListDispatchRunsInput,
) -> dict[str, Any]:
    return _list_metadata(
        runtime.require_application().list_dispatch_runs(
            arguments.session_id,
            limit=arguments.limit,
        )
    )


def get_dispatch_run(
    runtime: McpRuntime,
    arguments: GetDispatchRunInput,
) -> ToolOutcome:
    payload = runtime.require_application().get_dispatch_run(arguments.run_id)
    actions = [action for action in (_filler_action(payload),) if action is not None]
    state = _status(payload)
    if state in {"ready", "running", "finalizing"}:
        claim = _claim_next_action(
            arguments.run_id, sequence=str(payload.get("completed_batch_count") or 0)
        )
        actions.append(finish_run(claim) if state == "finalizing" else claim)
    elif not actions and state == "completed" and payload.get("session_id"):
        actions = [what_is_next(str(payload["session_id"]))]
    return ToolOutcome(result=_metadata(payload), next_actions=actions)


def inspect_dispatch_split_boundaries(
    runtime: McpRuntime, arguments: InspectDispatchSplitBoundariesInput
) -> dict[str, Any]:
    return runtime.require_application().inspect_dispatch_split_boundaries(**arguments.model_dump())


def claim_dispatch_batch(
    runtime: McpRuntime,
    arguments: ClaimDispatchBatchInput,
) -> ToolOutcome:
    result = runtime.require_application().claim_dispatch_batch(
        arguments.run_id,
        lease_seconds=arguments.lease_seconds,
        idempotency_key=arguments.idempotency_key,
    )
    if not isinstance(result.get("batch"), dict):
        return _receipt(arguments.run_id, result, sequence=after_claim(arguments.idempotency_key))
    projected = _claim(result)
    if arguments.packet_format == "compact":
        projected = _compact_claim(
            projected,
            known_manifest_hash=arguments.known_manifest_hash,
        )
    next_actions = []
    if _is_completed(result):
        next_actions.append(_get_next_action(arguments.run_id))
    elif _status({"status": result.get("batch_status")}) == "completed":
        next_actions.append(
            _claim_next_action(
                arguments.run_id,
                sequence=str(result.get("batch_id") or "completed"),
            )
        )
    else:
        rows = (
            "translations"
            if (result.get("task") or {}).get("kind") == "translation"
            else "operations"
        )
        next_actions += submit_batch(
            "pandrator_submit_dispatch_batch",
            result,
            f'result={{"kind": "{"translation" if rows == "translations" else "correction"}", '
            f'"{rows}": [...]}}',
        )
    return ToolOutcome(result=projected, next_actions=next_actions)


def renew_dispatch_batch(
    runtime: McpRuntime,
    arguments: RenewDispatchBatchInput,
) -> dict[str, Any]:
    return _lease(
        runtime.require_application().renew_dispatch_batch(
            arguments.batch_id,
            lease_token=arguments.lease_token,
            lease_seconds=arguments.lease_seconds,
            idempotency_key=arguments.idempotency_key,
        )
    )


def release_dispatch_batch(
    runtime: McpRuntime,
    arguments: ReleaseDispatchBatchInput,
) -> dict[str, Any]:
    return _lease(
        runtime.require_application().release_dispatch_batch(
            arguments.batch_id,
            lease_token=arguments.lease_token,
            idempotency_key=arguments.idempotency_key,
        )
    )


def submit_dispatch_batch(
    runtime: McpRuntime,
    arguments: SubmitDispatchBatchInput,
) -> ToolOutcome:
    result = runtime.require_application().submit_dispatch_batch(
        arguments.batch_id,
        lease_token=arguments.lease_token,
        result=_native_submit_result(arguments.result),
        response_text=arguments.response_text,
        context_delta=arguments.context_delta.model_dump(mode="json"),
        idempotency_key=arguments.idempotency_key,
    )
    # A refused batch comes back, so its ID alone would repeat an old claim.
    lease = hashlib.sha256(arguments.lease_token.encode()).hexdigest()[:12]
    return _receipt(_run_id(result), result, sequence=f"{arguments.batch_id}:{lease}")


def _receipt(run_id: str | None, result: dict[str, Any], *, sequence: str) -> ToolOutcome:
    """What a batch or a finished run brought, and what comes after it."""

    projected = _submission(result)
    next_actions: list[NextAction] = []
    filler = _filler_action(result)
    if filler is not None:
        next_actions.append(filler)
    if _is_completed(result) and run_id:
        next_actions.append(_get_next_action(run_id))
    elif run_id and result.get("run_status") == "finalizing":
        next_actions.append(finish_run(_claim_next_action(run_id, sequence=sequence)))
    # A running run has a batch to claim, be it the next one or this one again.
    elif run_id and (_is_accepted(result) or result.get("run_status") == "running"):
        next_actions.append(
            _claim_next_action(run_id, sequence=sequence, note=IF_THE_MANIFEST_IS_KNOWN)
        )
    return ToolOutcome(result=projected, next_actions=next_actions)
