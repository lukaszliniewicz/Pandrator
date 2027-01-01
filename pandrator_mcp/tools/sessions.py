"""Model-safe session reads and revision-safe writes."""

from __future__ import annotations

import os
import re
import unicodedata
from functools import cache
from pathlib import Path
from typing import Any

from ..briefly import known, one_page
from ..context import McpRuntime
from ..errors import NextAction, PandratorMcpError
from ..next_steps import follow_work
from ..results import ToolOutcome
from ..schemas import (
    AttachExistingSourceInput,
    CreateSessionInput,
    DeleteOutputInput,
    GetSessionInput,
    GetSessionSettingsInput,
    GetWorkflowInput,
    ImportSourceUrlInput,
    ImportSubtitlesInput,
    ListSessionsInput,
    ListSourcesInput,
    PatchSessionSettingsInput,
    PatchSubtitleCuesInput,
    PreviewSubtitlesInput,
    ReplaceSubtitleTextInput,
    RestoreSessionInput,
    TrashSessionInput,
    UpdateSessionInput,
    UpdateSessionSettingsInput,
)
from ..schemas.common import WarningMessage, is_private_setting_name
from ..waits import wait_ceiling
from ..work_mapping import application_work_reference
from .e2e import _open_contained_file


def _session_projection(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "name": item.get("name"),
        "workflow_kind": item.get("workflow_kind"),
        "interface_mode": item.get("interface_mode") or "advanced",
        "source_language": item.get("source_language"),
        "target_language": item.get("target_language"),
        "workflow_preset": item.get("workflow_preset"),
        "included_stages": list(
            item.get("included_stages") or item.get("included_stages_json") or ()
        )[:20],
        "status": item.get("status"),
        "revision": item.get("revision"),
        "created_at": item.get("created_at"),
        "updated_at": item.get("updated_at"),
    }


def _safe_setting_value(
    value: Any,
    *,
    depth: int = 0,
) -> Any:
    if depth > 10:
        return None
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for raw_key, item in list(value.items())[:500]:
            key = str(raw_key)[:120]
            if is_private_setting_name(key):
                continue
            result[key] = _safe_setting_value(
                item,
                depth=depth + 1,
            )
        return result
    if isinstance(value, (list, tuple)):
        return [_safe_setting_value(item, depth=depth + 1) for item in list(value)[:500]]
    if isinstance(value, str):
        return value[:20_000]
    return value


def _artifact_projection(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    return {
        key: item.get(key)
        for key in (
            "id",
            "version",
            "kind",
            "role",
            "mime_type",
            "size_bytes",
            "state",
            "settings_hash",
            "parent_ids",
            "created_at",
            "is_selected",
        )
        if key in item
    }


def _workflow_projection(payload: dict[str, Any]) -> dict[str, Any]:
    stages: list[dict[str, Any]] = []
    source_stages = payload.get("stages")
    source_stages = source_stages if isinstance(source_stages, list) else []
    for source in source_stages[:50]:
        if not isinstance(source, dict):
            continue
        stage = {
            key: source.get(key)
            for key in (
                "number",
                "key",
                "title",
                "explanation",
                "status",
                "stale_reason",
                "executable",
                "toggle",
                "toggle_only",
                "enabled",
                "optimization_timing",
                "included",
                "required",
                "selected_artifact_id",
                "selection_revision",
                "artifact_history_total",
                "artifact_history_has_more",
                "artifact_history_next_before_version",
                "job_id",
                "progress",
                "usage",
            )
            if key in source
        }
        stage["artifact"] = _artifact_projection(source.get("artifact"))
        history = source.get("artifacts")
        history = history if isinstance(history, list) else []
        stage["artifacts"] = [
            projected
            for item in history[:20]
            if (projected := _artifact_projection(item)) is not None
        ]
        stages.append(stage)
    sources: list[dict[str, Any]] = []
    source_items = payload.get("sources")
    source_items = source_items if isinstance(source_items, list) else []
    for item in source_items[:50]:
        if not isinstance(item, dict):
            continue
        sources.append(
            {
                "id": item.get("id"),
                "filename": str(item.get("filename") or "")[:255],
                "kind": item.get("kind"),
                "role": item.get("role"),
            }
        )
    return {
        "schema_version": "1",
        "session_id": payload.get("session_id"),
        "workflow_kind": payload.get("workflow_kind"),
        "workflow_preset": payload.get("workflow_preset"),
        "revision": payload.get("revision"),
        "stages": stages,
        "sources": sources,
    }


def list_sessions(
    runtime: McpRuntime,
    arguments: ListSessionsInput,
) -> dict[str, Any]:
    payload = runtime.require_application().list_sessions(
        query=arguments.query,
        include_trashed=arguments.include_trashed or arguments.state == "trashed",
    )
    items = payload.get("items")
    items = items if isinstance(items, list) else []
    query_term = arguments.query.strip().casefold() if arguments.query else None
    filtered = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if arguments.workflow_kind and item.get("workflow_kind") != arguments.workflow_kind:
            continue
        if arguments.state and item.get("status") != arguments.state:
            continue
        if query_term:
            match_fields = (
                str(item.get("name") or ""),
                str(item.get("id") or ""),
                str(item.get("source_language") or ""),
                str(item.get("target_language") or ""),
            )
            if not any(query_term in field.casefold() for field in match_fields):
                continue
        filtered.append(
            known(
                {
                    **_session_projection(item),
                    # Where its sources are, and until when it can come back.
                    **{key: item.get(key) for key in ("workspace_id", "trashed_at", "purge_after")},
                }
            )
        )
    return {"schema_version": "1", **one_page(filtered, arguments.limit, arguments.offset)}


def trash_session(
    runtime: McpRuntime,
    arguments: TrashSessionInput,
) -> ToolOutcome:
    """Move one session to recoverable trash using its current revision."""

    result = runtime.require_application().trash_session(
        arguments.session_id,
        expected_revision=arguments.expected_revision,
    )
    return ToolOutcome(
        result={
            "schema_version": "1",
            **_session_projection(result),
        },
        next_actions=[
            NextAction(
                tool="pandrator_list_sessions",
                arguments={"include_trashed": True, "limit": 50},
                reason="Inspect recoverable sessions in trash or restore the selected session.",
            )
        ],
    )


def restore_session(
    runtime: McpRuntime,
    arguments: RestoreSessionInput,
) -> ToolOutcome:
    """Restore one trashed session using its current revision."""

    result = runtime.require_application().restore_session(
        arguments.session_id,
        expected_revision=arguments.expected_revision,
    )
    return ToolOutcome(
        result={
            "schema_version": "1",
            **_session_projection(result),
        },
        next_actions=[
            NextAction(
                tool="pandrator_get_session",
                arguments={"session_id": arguments.session_id},
                reason="Confirm the restored session and its current revision.",
            )
        ],
    )


def delete_output(
    runtime: McpRuntime,
    arguments: DeleteOutputInput,
) -> ToolOutcome:
    """Permanently remove one explicitly requested session output file."""

    result = runtime.require_application().delete_output(
        arguments.session_id,
        arguments.artifact_id,
    )
    return ToolOutcome(
        result={
            "schema_version": "1",
            "artifact_id": result.get("artifact_id") or arguments.artifact_id,
            "state": "deleted",
        },
        next_actions=[
            NextAction(
                tool="pandrator_list_artifacts",
                arguments={"session_id": arguments.session_id, "limit": 50},
                reason="Refresh the session artifact inventory after permanent output removal.",
            )
        ],
    )


def get_session(
    runtime: McpRuntime,
    arguments: GetSessionInput,
) -> dict[str, Any]:
    return {
        "schema_version": "1",
        **_session_projection(runtime.require_application().get_session(arguments.session_id)),
    }


def get_workflow(
    runtime: McpRuntime,
    arguments: GetWorkflowInput,
) -> dict[str, Any]:
    return _workflow_projection(
        runtime.require_application().get_workflow(arguments.session_id, summary=True)
    )


def get_session_settings(
    runtime: McpRuntime,
    arguments: GetSessionSettingsInput,
) -> dict[str, Any]:
    payload = runtime.require_application().get_session_settings(
        arguments.session_id,
        arguments.section,
    )
    return {
        "schema_version": "1",
        "session_id": arguments.session_id,
        "section": payload.get("section") or arguments.section,
        "override": (
            _safe_setting_value(payload.get("override"))
            if isinstance(payload.get("override"), dict)
            else {}
        ),
        "effective": (
            _safe_setting_value(payload.get("effective"))
            if isinstance(payload.get("effective"), dict)
            else {}
        ),
        "session_context": (
            _safe_setting_value(payload.get("session_context"))
            if isinstance(payload.get("session_context"), dict)
            else {}
        ),
        "revision": payload.get("revision"),
        "global_revision": payload.get("global_revision"),
        # Origins only, never the raw layers, so the reply stays small.
        "origins": (payload.get("origins") if isinstance(payload.get("origins"), dict) else {}),
        **(
            {
                "subtitle_settings_provenance": payload.get("subtitle_settings_provenance"),
                "subtitle_profiles": payload.get("subtitle_profiles"),
                "subtitle_automatic_profiles": payload.get("subtitle_automatic_profiles"),
                "subtitle_profile_scope": payload.get("subtitle_profile_scope"),
            }
            if arguments.section == "subtitles"
            else {}
        ),
    }


def list_sources(
    runtime: McpRuntime,
    arguments: ListSourcesInput,
) -> dict[str, Any]:
    payload = runtime.require_application().list_sources(
        include_trashed=arguments.state == "trashed",
        **({"workspace_id": arguments.workspace_id} if arguments.workspace_id else {}),
    )
    source = payload.get("items")
    source = source if isinstance(source, list) else []
    items: list[dict[str, Any]] = []
    query = str(arguments.query or "").casefold().strip()
    requested_kind = str(arguments.kind or "").casefold().strip()
    requested_mime = str(arguments.mime_type or "").casefold().strip()
    for item in source:
        if not isinstance(item, dict):
            continue
        if item.get("state") != arguments.state:
            continue
        if query and query not in str(item.get("display_name") or "").casefold():
            continue
        if requested_kind and str(item.get("kind") or "").casefold() != requested_kind:
            continue
        if requested_mime and str(item.get("mime_type") or "").casefold() != requested_mime:
            continue
        items.append(
            {
                "source_asset_id": item.get("id"),
                "workspace_id": item.get("workspace_id"),
                "artifact_id": item.get("artifact_id"),
                "display_name": item.get("display_name"),
                "kind": item.get("kind"),
                "mime_type": item.get("mime_type"),
                "size_bytes": item.get("size_bytes"),
                "state": item.get("state"),
                "revision": item.get("revision"),
                "reference_count": item.get("reference_count"),
                "current_reference_count": item.get("current_reference_count"),
                "created_at": item.get("created_at"),
                "updated_at": item.get("updated_at"),
            }
        )
    listed = one_page(items, arguments.limit, arguments.offset)
    return {"schema_version": "1", **listed, "items": [known(item) for item in listed["items"]]}


def create_session(
    runtime: McpRuntime,
    arguments: CreateSessionInput,
) -> ToolOutcome:
    result = runtime.require_application().create_session(
        name=arguments.name,
        workflow_kind=arguments.workflow_kind,
        interface_mode=arguments.interface_mode,
        source_language=arguments.source_language,
        target_language=arguments.target_language,
        workflow_preset=arguments.workflow_preset,
        included_stages=arguments.included_stages,
        multilingual_setup=arguments.multilingual_setup,
        idempotency_key=arguments.idempotency_key,
        **({"workspace_id": arguments.workspace_id} if arguments.workspace_id is not None else {}),
    )
    session = {
        "schema_version": "1",
        **_session_projection(result),
    }
    return ToolOutcome(
        result=session,
        next_actions=[
            NextAction(
                tool=(
                    "pandrator_get_translation_project"
                    if arguments.multilingual_setup
                    else "pandrator_list_sources"
                ),
                arguments=(
                    {"session_id": result["id"]}
                    if arguments.multilingual_setup
                    else {
                        "state": "current",
                        "limit": 50,
                        **(
                            {"workspace_id": result["workspace_id"]}
                            if result.get("workspace_id")
                            else {}
                        ),
                    }
                ),
                reason=(
                    "Inspect deferred language setup and correction readiness."
                    if arguments.multilingual_setup
                    else "Inspect reusable sources before attaching one to the new session."
                ),
            )
        ],
    )


def update_session(
    runtime: McpRuntime,
    arguments: UpdateSessionInput,
) -> ToolOutcome:
    result = runtime.require_application().update_session(
        arguments.session_id,
        expected_revision=arguments.expected_revision,
        changes=arguments.changes(),
        idempotency_key=arguments.idempotency_key,
    )
    session = {
        "schema_version": "1",
        **_session_projection(result),
    }
    return ToolOutcome(
        result=session,
        next_actions=[
            NextAction(
                tool="pandrator_get_workflow",
                arguments={"session_id": arguments.session_id},
                reason=("Inspect how the revised session changes workflow prerequisites."),
            )
        ],
    )


def import_source_url(
    runtime: McpRuntime,
    arguments: ImportSourceUrlInput,
) -> ToolOutcome:
    """Queue one public-URL download and return its durable work handle."""

    payload = runtime.require_application().import_source_url(
        arguments.session_id,
        url=arguments.url,
    )
    work = application_work_reference(payload)
    if not work.id:
        raise PandratorMcpError(
            "downstream_unavailable",
            "Pandrator queued the source download without returning a work ID.",
        )
    return ToolOutcome(
        result={
            "schema_version": "1",
            "session_id": arguments.session_id,
            "url": arguments.url,
            "kind": str(payload.get("kind") or "source.download_url"),
            "work": work.model_dump(mode="json"),
        },
        work=work,
        next_actions=[
            follow_work(
                work.id,
                wait_seconds=wait_ceiling(runtime),
                reason=(
                    "Poll the download until it is terminal, then inspect the workflow "
                    "prerequisites; the download attaches the source only on success."
                ),
            )
        ],
    )


def attach_existing_source(
    runtime: McpRuntime,
    arguments: AttachExistingSourceInput,
) -> ToolOutcome:
    result = runtime.require_application().attach_existing_source(
        arguments.session_id,
        source_asset_id=arguments.source_asset_id,
        role=arguments.role,
        expected_session_revision=(arguments.expected_session_revision),
        idempotency_key=arguments.idempotency_key,
    )
    safe = {
        "schema_version": "1",
        "attachment_id": result.get("id"),
        "session_id": result.get("session_id"),
        "source_asset_id": result.get("source_asset_id"),
        "role": result.get("role"),
        "is_current": bool(result.get("is_current")),
        "attachment_revision": result.get("revision"),
        "session_revision": result.get("session_revision"),
    }
    return ToolOutcome(
        result=safe,
        next_actions=[
            NextAction(
                tool="pandrator_get_workflow",
                arguments={"session_id": arguments.session_id},
                reason=("Inspect the workflow and prerequisites after the source attachment."),
            )
        ],
    )


def update_session_settings(
    runtime: McpRuntime,
    arguments: UpdateSessionSettingsInput,
) -> ToolOutcome:
    result = runtime.require_application().update_session_settings(
        arguments.session_id,
        section=arguments.section,
        value=arguments.value,
        expected_revision=arguments.expected_revision,
        idempotency_key=arguments.idempotency_key,
    )
    safe = {
        "schema_version": "1",
        "session_id": arguments.session_id,
        "section": result.get("section") or arguments.section,
        "override": (
            _safe_setting_value(result.get("override"))
            if isinstance(result.get("override"), dict)
            else {}
        ),
        "revision": result.get("revision"),
    }
    return ToolOutcome(
        result=safe,
        next_actions=[
            NextAction(
                tool="pandrator_get_session_settings",
                arguments={
                    "session_id": arguments.session_id,
                    "section": arguments.section,
                },
                reason=(
                    "Review the effective settings and new revision before planning execution."
                ),
            )
        ],
    )


def patch_session_settings(
    runtime: McpRuntime,
    arguments: PatchSessionSettingsInput,
) -> ToolOutcome:
    result = runtime.require_application().patch_session_settings(
        arguments.session_id,
        section=arguments.section,
        value=arguments.value,
        expected_revision=arguments.expected_revision,
        idempotency_key=arguments.idempotency_key,
    )
    safe = {
        "schema_version": "1",
        "session_id": arguments.session_id,
        "section": result.get("section") or arguments.section,
        "override": (
            _safe_setting_value(result.get("override"))
            if isinstance(result.get("override"), dict)
            else {}
        ),
        "revision": result.get("revision"),
    }
    return ToolOutcome(
        result=safe,
        next_actions=[
            NextAction(
                tool="pandrator_get_session_settings",
                arguments={
                    "session_id": arguments.session_id,
                    "section": arguments.section,
                },
                reason=(
                    "Review the effective settings and new revision before planning execution."
                ),
            )
        ],
    )


STAGE_ALIASES: dict[str, str] = {
    "transcribe": "transcription",
    "transcription": "transcription",
    "correct": "correction",
    "correction": "correction",
    "translate": "translation",
    "translation": "translation",
    "tts_optimized": "tts_optimization",
    "tts_optimization": "tts_optimization",
}
STAGE_ORDER: tuple[str, ...] = (
    "tts_optimization",
    "translation",
    "correction",
    "transcription",
)


def _public_subtitle_ordinal(cue: dict[str, Any], fallback_index: int) -> int:
    """Convert the application's zero-based Segment.ordinal to the MCP's one-based cue number."""

    raw = cue.get("ordinal")
    if raw is None:
        return fallback_index + 1
    try:
        return int(raw) + 1
    except (TypeError, ValueError):
        return fallback_index + 1


def _subtitle_review_fields(cue: dict[str, Any]) -> dict[str, Any]:
    """Carry source identity and review evidence through display-only edits."""
    return {
        key: cue[key]
        for key in (
            "id",
            "turn_id",
            "source_passage_ids",
            "starts_new_turn",
            "review_state",
            "review_note",
            "evidence_ids",
            "uncertain_source_cue_ids",
        )
        if key in cue
    }


def _exact_subtitle_edit_source(
    application: Any,
    session_id: str,
    target: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve the active document to its artifact-owned display references."""
    if not target.get("document_id") or not target.get("revision_id"):
        return target, {}
    catalog = application.get_subtitle_catalog(session_id)
    item = next(
        (
            row
            for row in catalog.get("items", [])
            if row.get("document_id") == target["document_id"]
            and row.get("revision_id") == target["revision_id"]
        ),
        None,
    )
    if item is None:
        raise PandratorMcpError(
            "not_found", "The active subtitle revision has no reviewable artifact."
        )
    artifact_id = item["artifact_id"]
    review = application.review_subtitles(session_id, artifact_ids=[artifact_id])
    column = next(
        (row for row in review.get("columns", []) if row.get("artifact_id") == artifact_id), None
    )
    if column is None or column.get("revision_id") != target["revision_id"]:
        raise PandratorMcpError(
            "revision_conflict", "Subtitle source changed; refresh the preview."
        )
    return column, {
        "source_artifact_id": artifact_id,
        "expected_source_hash": column["source_content_hash"],
    }


# Answers name every change and show this many of them.
_CHANGES_SHOWN = 20
# Scripts written without spaces between words: Thai, Lao, Burmese, Khmer,
# Japanese kana and Chinese characters.
_UNSPACED = re.compile(
    "[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3040-\u30ff\u31f0-\u31ff"
    "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff66-\uff9f\U00020000-\U0003134f]"
)
# The stages a later one is made from.
_LATER_STAGE_PAGES = 10


def _ranges(ordinals: list[int]) -> str:
    """Every ordinal, briefly: "1-4, 7, 9-12"."""

    runs: list[list[int]] = []
    for ordinal in sorted(ordinals):
        if runs and ordinal == runs[-1][1] + 1:
            runs[-1][1] = ordinal
        else:
            runs.append([ordinal, ordinal])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in runs)


def _missing_stage(stage: str, session_id: str, available: list[str]) -> PandratorMcpError:
    there = ", ".join(available) if available else "none"
    return PandratorMcpError(
        "not_found",
        f"Stage '{stage}' subtitles not found in session '{session_id}'. "
        f"Stages with subtitles: {there}.",
        details={"available_stages": available},
    )


def _read_stage(
    application: Any, session_id: str, requested: str | None
) -> tuple[str | None, dict[str, Any] | None]:
    """One stage's subtitles; without a name, the furthest stage there is."""

    wanted = STAGE_ALIASES.get(requested, requested) if requested else STAGE_ORDER[0]
    payload = application.get_subtitles(session_id, stage=wanted, rows=False)
    stages = payload.get("stages") or {}
    available = payload.get("available_stages")
    if available is None:
        available = list(stages)
    if requested:
        name = wanted if wanted in stages else requested
        if name not in stages:
            raise _missing_stage(requested, session_id, list(available))
        return name, stages[name]
    # The other names are what some older apps used.
    order = [
        name
        for key in STAGE_ORDER
        for name in (key, *(a for a, k in STAGE_ALIASES.items() if k == key and a != key))
    ]
    found = next((name for name in order if name in available), None)
    if found is not None and found not in stages:
        payload = application.get_subtitles(session_id, stage=found, rows=False)
        stages = payload.get("stages") or {}
    return found, stages.get(found) if found else None


def _same_call_or_moved(
    session_id: str, stage: str, expected: int, current: int, look: dict[str, Any]
) -> PandratorMcpError:
    preview = {"session_id": session_id, "stage": stage, **look}
    return PandratorMcpError(
        "revision_conflict",
        f"Subtitle revision conflict: expected {expected} but active is {current}. "
        "If you sent this call before, it may already have been applied: check with "
        "pandrator_preview_subtitles before you change anything again.",
        details={"expected_revision": expected, "active_revision": current},
        next_actions=[
            NextAction(
                tool="pandrator_preview_subtitles",
                arguments=preview,
                reason="See whether the change is already there.",
            )
        ],
    )


@cache
def _word_character() -> str:
    r"""What counts as part of a word: letters, digits, "_" and combining marks.

    ``\w`` leaves the marks out, which would end "cafe" inside a "café"
    written with a separate accent. Variation selectors are not letters' marks.
    """

    spans: list[list[int]] = []
    # Every script's marks are below this.
    for code in range(0x20000):
        if 0xFE00 <= code <= 0xFE0F or unicodedata.category(chr(code))[0] != "M":
            continue
        if spans and spans[-1][1] == code - 1:
            spans[-1][1] = code
        else:
            spans.append([code, code])
    marks = "".join(
        chr(first) if first == last else f"{chr(first)}-{chr(last)}" for first, last in spans
    )
    return rf"[\w{marks}]"


def _word_pattern(term: str, *, match_case: bool, whole_word: bool) -> tuple[re.Pattern, bool]:
    """Find plain text; the flag says that whole_word could not apply."""

    unspaced = whole_word and bool(_UNSPACED.search(term))
    body = re.escape(term)
    if whole_word and not unspaced:
        # A border only where the term itself begins or ends in a word, so
        # that "Dr." and "C++" are found.
        word = _word_character()
        if re.match(word, term[0]):
            body = f"(?<!{word}){body}"
        if re.match(word, term[-1]):
            body += f"(?!{word})"
    return re.compile(body, 0 if match_case else re.IGNORECASE), unspaced


def _artifact_states(application: Any, session_id: str) -> dict[str, tuple[str, str]]:
    """Role and state of the project's files, to tell what an import outdated.

    A list that cannot be read is no reason to fail: the note is then left out.
    """

    states: dict[str, tuple[str, str]] = {}
    for page in range(_LATER_STAGE_PAGES):
        try:
            listed = application.list_artifacts(
                session_id=session_id, limit=100, offset=page * 100, summary=True
            )
        except PandratorMcpError:
            return {}
        items = listed.get("items") or []
        for item in items:
            states[str(item.get("id"))] = (str(item.get("role")), str(item.get("state")))
        if len(items) < 100:
            break
    return states


def preview_subtitles(
    runtime: McpRuntime,
    arguments: PreviewSubtitlesInput,
) -> dict[str, Any]:
    application = runtime.require_application()
    session_id = arguments.session_id
    cues: list[dict[str, Any]] = []
    selected_stage: str | None = arguments.stage
    language = None
    revision = None
    artifact_id = arguments.artifact_id

    if arguments.artifact_id:
        review_data = application.review_subtitles(
            session_id,
            artifact_ids=[arguments.artifact_id],
        )
        columns = review_data.get("columns") or []
        if columns and isinstance(columns[0], dict):
            col = columns[0]
            selected_stage = col.get("stage") or selected_stage
            language = col.get("language")
            revision = col.get("revision")
            cues = list(col.get("segments") or [])
    else:
        selected_stage, target_info = _read_stage(application, session_id, arguments.stage)
        if target_info and isinstance(target_info, dict):
            language = target_info.get("language")
            revision = target_info.get("revision")
            cues = list(target_info.get("segments") or [])

    total_cues = len(cues)
    matched_cues = cues
    if arguments.query and arguments.query.strip():
        term = arguments.query.strip().casefold()
        matched_cues = [
            cue
            for cue in cues
            if term in str(cue.get("text") or "").casefold()
            or term in str(cue.get("speaker") or "").casefold()
        ]

    offset = arguments.offset
    limit = arguments.limit
    next_start_ordinal = None

    if arguments.around_ordinal is not None:
        target_ord = arguments.around_ordinal
        target_idx = next(
            (i for i, c in enumerate(matched_cues) if _public_subtitle_ordinal(c, i) == target_ord),
            max(0, min(len(matched_cues) - 1, target_ord - 1)) if matched_cues else 0,
        )
        ctx = arguments.context
        start_idx = max(0, target_idx - ctx)
        end_idx = min(len(matched_cues), target_idx + ctx + 1)
        sliced = matched_cues[start_idx:end_idx]
        offset = start_idx
        limit = len(sliced)
    elif arguments.start_ordinal is not None or arguments.end_ordinal is not None:
        start_ord = arguments.start_ordinal or 1
        end_ord = arguments.end_ordinal or (total_cues + 1)
        ranged = [
            (_public_subtitle_ordinal(c, i), c)
            for i, c in enumerate(matched_cues)
            if start_ord <= _public_subtitle_ordinal(c, i) <= end_ord
        ]
        sliced = [c for _ordinal, c in ranged[:limit]]
        if len(ranged) > limit:
            next_start_ordinal = ranged[limit][0]
        offset = max(0, start_ord - 1)
    else:
        sliced = matched_cues[offset : offset + limit]

    projected_cues = [
        {
            **_subtitle_review_fields(cue),
            "ordinal": _public_subtitle_ordinal(cue, offset + idx),
            "start_ms": int(cue.get("start_ms", 0)),
            "end_ms": int(cue.get("end_ms", 0)),
            "speaker": cue.get("speaker"),
            "text": str(cue.get("text") or ""),
        }
        for idx, cue in enumerate(sliced)
        if isinstance(cue, dict)
    ]

    return {
        "schema_version": "1",
        "session_id": session_id,
        "stage": selected_stage,
        "language": language,
        "artifact_id": artifact_id,
        "revision": revision,
        "total_cues": total_cues,
        "matched_cues": len(matched_cues),
        "offset": offset,
        "limit": limit,
        **({"next_start_ordinal": next_start_ordinal} if next_start_ordinal else {}),
        "cues": projected_cues,
    }


def replace_subtitle_text(
    runtime: McpRuntime,
    arguments: ReplaceSubtitleTextInput,
) -> ToolOutcome:
    application = runtime.require_application()
    session_id = arguments.session_id
    stage_key = STAGE_ALIASES.get(arguments.stage, arguments.stage)
    payload = application.get_subtitles(session_id, stage=stage_key, rows=False)
    stages = payload.get("stages") or {}
    if stage_key not in stages and arguments.stage in stages:
        stage_key = arguments.stage
    if stage_key not in stages:
        available = payload.get("available_stages")
        raise _missing_stage(
            arguments.stage, session_id, list(stages if available is None else available)
        )
    target_info = stages[stage_key]
    current_revision = int(target_info.get("revision") or 1)
    if current_revision != arguments.expected_revision:
        look = {
            "query": (arguments.replacement_text.strip() or arguments.search_text.strip())[:100]
        }
        raise _same_call_or_moved(
            session_id, stage_key, arguments.expected_revision, current_revision, look
        )
    target_info, source_guards = _exact_subtitle_edit_source(application, session_id, target_info)
    raw_segments = list(target_info.get("segments") or [])
    if not raw_segments:
        raise PandratorMcpError(
            "validation_error",
            f"Stage '{arguments.stage}' contains no subtitle cues to modify.",
        )

    search_text = arguments.search_text
    replacement = arguments.replacement_text

    unspaced = False
    if arguments.is_regex:
        flags = 0 if arguments.match_case else re.IGNORECASE
        try:
            pattern = re.compile(search_text, flags)
        except re.error as err:
            raise PandratorMcpError(
                "validation_error",
                f"Invalid regular expression: {err}",
            ) from err
        replacer: Any = replacement
    else:
        pattern, unspaced = _word_pattern(
            search_text, match_case=arguments.match_case, whole_word=arguments.whole_word
        )
        # Plain text: a backslash or a written \n stays what was typed.
        replacer = lambda _match: replacement  # noqa: E731
    warnings: list[WarningMessage] = []
    if unspaced:
        warnings.append(
            WarningMessage(
                code="whole_word_not_applied",
                message=(
                    "The search text is in a script written without spaces, so it was "
                    "found inside longer text too."
                ),
            )
        )

    changes: list[dict[str, Any]] = []
    modified_segments: list[dict[str, Any]] = []

    for idx, seg in enumerate(raw_segments):
        orig_text = str(seg.get("text") or "")
        start_ms = int(seg.get("start_ms") or 0)
        end_ms = int(seg.get("end_ms") or 0)
        speaker = seg.get("speaker")
        ordinal = _public_subtitle_ordinal(seg, idx)

        try:
            new_text, count = pattern.subn(replacer, orig_text)
        except (re.error, IndexError) as err:
            raise PandratorMcpError(
                "validation_error",
                f"The replacement text does not fit the pattern ({err}). Write \\1 for "
                "the first group, or set is_regex to false.",
            ) from err

        if count > 0 and new_text != orig_text:
            changes.append(
                {
                    "ordinal": ordinal,
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "speaker": speaker,
                    "before": orig_text,
                    "after": new_text,
                }
            )

        modified_segments.append(
            {
                **_subtitle_review_fields(seg),
                "start_ms": start_ms,
                "end_ms": end_ms,
                "text": new_text,
                "speaker": speaker,
            }
        )

    if not changes:
        return ToolOutcome(
            result={
                "schema_version": "1",
                "session_id": session_id,
                "stage": stage_key,
                "revision": current_revision,
                "dry_run": arguments.dry_run,
                "modified_count": 0,
                "changes": [],
                "message": f"No occurrences of '{search_text}' found in stage '{stage_key}'.",
            },
            warnings=warnings,
        )

    if arguments.dry_run:
        application.save_subtitle_review(
            session_id,
            stage_key,
            expected_revision=arguments.expected_revision,
            segments=modified_segments,
            idempotency_key=arguments.idempotency_key,
            dry_run=True,
            **source_guards,
        )
        return ToolOutcome(
            result={
                "schema_version": "1",
                "session_id": session_id,
                "stage": stage_key,
                "revision": current_revision,
                "dry_run": True,
                "validated": True,
                "modified_count": len(changes),
                "changed_ordinals": _ranges([c["ordinal"] for c in changes]),
                "changes": changes[:_CHANGES_SHOWN],
                "message": f"Dry-run found {len(changes)} cue(s) matching '{search_text}'.",
            },
            warnings=warnings,
            next_actions=[
                NextAction(
                    tool="pandrator_replace_subtitle_text",
                    arguments={
                        "session_id": session_id,
                        "stage": stage_key,
                        "expected_revision": current_revision,
                        "search_text": search_text,
                        "replacement_text": replacement,
                        "match_case": arguments.match_case,
                        "whole_word": arguments.whole_word,
                        "is_regex": arguments.is_regex,
                        "dry_run": False,
                        "idempotency_key": arguments.idempotency_key,
                    },
                    reason="Commit the reviewed subtitle text replacement.",
                )
            ],
        )

    saved = application.save_subtitle_review(
        session_id,
        stage_key,
        expected_revision=arguments.expected_revision,
        segments=modified_segments,
        idempotency_key=arguments.idempotency_key,
        **source_guards,
    )

    next_actions = [
        NextAction(
            tool="pandrator_preview_subtitles",
            arguments={
                "session_id": session_id,
                "stage": stage_key,
                "around_ordinal": changes[0]["ordinal"],
            },
            reason="Verify the updated subtitles in context.",
        )
    ]
    if stage_key in ("translation", "tts_optimization"):
        next_actions.append(
            NextAction(
                tool="pandrator_list_generation_segments",
                arguments={"session_id": session_id},
                reason="Inspect or regenerate generation segments for modified cues.",
            )
        )

    return ToolOutcome(
        result={
            "schema_version": "1",
            "session_id": session_id,
            "stage": stage_key,
            "revision": saved.get("revision"),
            "artifact_id": saved.get("artifact_id"),
            "document_id": saved.get("document_id"),
            "dry_run": False,
            "modified_count": len(changes),
            "changed_ordinals": _ranges([c["ordinal"] for c in changes]),
            "changes": changes[:_CHANGES_SHOWN],
        },
        warnings=warnings,
        next_actions=next_actions,
    )


def patch_subtitle_cues(
    runtime: McpRuntime,
    arguments: PatchSubtitleCuesInput,
) -> ToolOutcome:
    application = runtime.require_application()
    session_id = arguments.session_id
    stage_key = STAGE_ALIASES.get(arguments.stage, arguments.stage)
    payload = application.get_subtitles(session_id, stage=stage_key, rows=False)
    stages = payload.get("stages") or {}
    if stage_key not in stages and arguments.stage in stages:
        stage_key = arguments.stage
    if stage_key not in stages:
        available = payload.get("available_stages")
        raise _missing_stage(
            arguments.stage, session_id, list(stages if available is None else available)
        )
    target_info = stages[stage_key]
    current_revision = int(target_info.get("revision") or 1)
    if current_revision != arguments.expected_revision:
        look = {"around_ordinal": arguments.cues[0].ordinal}
        raise _same_call_or_moved(
            session_id, stage_key, arguments.expected_revision, current_revision, look
        )
    target_info, source_guards = _exact_subtitle_edit_source(application, session_id, target_info)
    raw_segments = list(target_info.get("segments") or [])
    if not raw_segments:
        raise PandratorMcpError(
            "validation_error",
            f"Stage '{arguments.stage}' contains no subtitle cues to patch.",
        )

    patches_by_ordinal = {patch.ordinal: patch for patch in arguments.cues}
    if len(patches_by_ordinal) != len(arguments.cues):
        raise PandratorMcpError("validation_error", "Cue patches must use unique ordinals.")
    max_ordinal = len(raw_segments)
    for ord_num in patches_by_ordinal:
        if ord_num < 1 or ord_num > max_ordinal:
            raise PandratorMcpError(
                "validation_error",
                f"Cue ordinal {ord_num} is out of bounds (document has {max_ordinal} cues).",
            )

    warnings: list[WarningMessage] = []
    for ignored in getattr(arguments, "_ignored_cue_fields", ()):
        ordinal = ignored.get("ordinal")
        fields = ", ".join(str(field) for field in ignored.get("fields") or ())
        label = f"Cue {ordinal}" if ordinal is not None else "A cue"
        warnings.append(
            WarningMessage(
                code="ignored_cue_fields",
                message=(
                    f"{label} ignored unknown field(s): {fields}. "
                    "Use ordinal, text, speaker, start_ms and end_ms."
                ),
            )
        )
    for patch in arguments.cues:
        if patch.model_extra:
            fields = ", ".join(sorted(str(field) for field in patch.model_extra))
            warnings.append(
                WarningMessage(
                    code="ignored_cue_fields",
                    message=(
                        f"Cue {patch.ordinal} ignored unknown field(s): {fields}. "
                        "Use ordinal, text, speaker, start_ms and end_ms."
                    ),
                )
            )

    applied_changes: list[dict[str, Any]] = []
    modified_segments: list[dict[str, Any]] = []

    for idx, seg in enumerate(raw_segments):
        public_ordinal = _public_subtitle_ordinal(seg, idx)
        orig_text = str(seg.get("text") or "")
        orig_speaker = seg.get("speaker")
        orig_start = int(seg.get("start_ms") or 0)
        orig_end = int(seg.get("end_ms") or 0)

        patch = patches_by_ordinal.get(public_ordinal)
        if patch:
            new_text = patch.text if patch.text is not None else orig_text
            new_speaker = patch.speaker if patch.speaker is not None else orig_speaker
            new_start = patch.start_ms if patch.start_ms is not None else orig_start
            new_end = patch.end_ms if patch.end_ms is not None else orig_end

            if (
                new_text != orig_text
                or new_speaker != orig_speaker
                or new_start != orig_start
                or new_end != orig_end
            ):
                applied_changes.append(
                    {
                        "ordinal": public_ordinal,
                        "before": {
                            "text": orig_text,
                            "speaker": orig_speaker,
                            "start_ms": orig_start,
                            "end_ms": orig_end,
                        },
                        "after": {
                            "text": new_text,
                            "speaker": new_speaker,
                            "start_ms": new_start,
                            "end_ms": new_end,
                        },
                    }
                )

            modified_segments.append(
                {
                    **_subtitle_review_fields(seg),
                    "start_ms": new_start,
                    "end_ms": new_end,
                    "text": new_text,
                    "speaker": new_speaker,
                    "review_state": seg.get("review_state") or "clear",
                    "review_note": seg.get("review_note") or "",
                    "evidence_ids": list(seg.get("evidence_ids") or []),
                    "uncertain_source_cue_ids": list(seg.get("uncertain_source_cue_ids") or []),
                }
            )
        else:
            modified_segments.append(
                {
                    **_subtitle_review_fields(seg),
                    "start_ms": orig_start,
                    "end_ms": orig_end,
                    "text": orig_text,
                    "speaker": orig_speaker,
                    "review_state": seg.get("review_state") or "clear",
                    "review_note": seg.get("review_note") or "",
                    "evidence_ids": list(seg.get("evidence_ids") or []),
                    "uncertain_source_cue_ids": list(seg.get("uncertain_source_cue_ids") or []),
                }
            )

    if not applied_changes:
        return ToolOutcome(
            result={
                "schema_version": "1",
                "session_id": session_id,
                "stage": stage_key,
                "revision": current_revision,
                "artifact_id": target_info.get("artifact_id"),
                "document_id": target_info.get("document_id"),
                "patched_count": 0,
                "patched_ordinals": [],
                "changes": [],
                "message": (f"No cue in stage '{stage_key}' differs from the stored values."),
            },
            warnings=warnings,
        )

    saved = application.save_subtitle_review(
        session_id,
        stage_key,
        expected_revision=arguments.expected_revision,
        segments=modified_segments,
        idempotency_key=arguments.idempotency_key,
        **source_guards,
    )

    next_actions = [
        NextAction(
            tool="pandrator_preview_subtitles",
            arguments={
                "session_id": session_id,
                "stage": stage_key,
                "around_ordinal": applied_changes[0]["ordinal"],
            },
            reason="Verify patched cues in context.",
        )
    ]
    if stage_key in ("translation", "tts_optimization"):
        next_actions.append(
            NextAction(
                tool="pandrator_list_generation_segments",
                arguments={"session_id": session_id},
                reason="Inspect or regenerate generation segments for modified cues.",
            )
        )

    return ToolOutcome(
        result={
            "schema_version": "1",
            "session_id": session_id,
            "stage": stage_key,
            "revision": saved.get("revision"),
            "artifact_id": saved.get("artifact_id"),
            "document_id": saved.get("document_id"),
            "patched_count": len(applied_changes),
            "patched_ordinals": [c["ordinal"] for c in applied_changes],
            "changes": applied_changes[:_CHANGES_SHOWN],
        },
        warnings=warnings,
        next_actions=next_actions,
    )


_SUBTITLE_FILE_LIMIT = 20 * 1024 * 1024
_CAPTION_TIMING = re.compile(
    r"^\s*(?:(\d{1,3}):)?([0-5]\d):([0-5]\d)[,.](\d{3})\s*-->\s*"
    r"(?:(\d{1,3}):)?([0-5]\d):([0-5]\d)[,.](\d{3})(?:\s.*)?$"
)
_VTT_VOICE = re.compile(r"^<v(?:\.[^\s>]+)?\s+([^>]+)>(.*?)(?:</v>([ \t]*))?$", re.DOTALL)
_SRT_SPEAKER = re.compile(r"^\[(?P<speaker>[^\]]+)\]:\s*(?P<text>.*)$", re.DOTALL)


def _read_subtitle_file(root: Path, resolved: Path) -> str:
    descriptor = _open_contained_file(root, resolved.relative_to(root).parts)
    with os.fdopen(descriptor, "rb") as handle:
        data = handle.read(_SUBTITLE_FILE_LIMIT + 1)
    if len(data) > _SUBTITLE_FILE_LIMIT:
        raise PandratorMcpError("validation_error", "Subtitle files must be 20 MB or smaller.")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise PandratorMcpError(
            "validation_error", "Save the subtitle file as UTF-8 and import it again."
        ) from error


def _parse_exact_captions(content: str, *, speaker_label: bool = False) -> list[dict[str, Any]]:
    """Read every caption of an approved SRT or WebVTT file, repairing nothing."""

    normalized = content.replace("\ufeff", "").replace("\r\n", "\n").replace("\r", "\n")
    webvtt = normalized.lstrip().startswith("WEBVTT")
    captions: list[dict[str, Any]] = []
    for block in re.split(r"\n[ \t]*\n+", normalized.strip("\n")):
        lines = block.strip("\n").split("\n")
        first = lines[0].split(maxsplit=1)
        if webvtt and first and first[0] in {"WEBVTT", "NOTE", "STYLE", "REGION"}:
            if first[0] == "WEBVTT" and any(map(_CAPTION_TIMING.match, lines)):
                raise PandratorMcpError(
                    "validation_error",
                    "Put an empty line between WEBVTT and the first caption, and import "
                    "the file again.",
                )
            continue
        if not block.strip():
            continue
        number = len(captions) + 1
        timing = next((index for index, line in enumerate(lines) if "-->" in line), None)
        match = None if timing is None else _CAPTION_TIMING.match(lines[timing])
        if timing is None or match is None:
            raise PandratorMcpError(
                "validation_error",
                f"Caption {number} has no readable timing line. Look for an empty line "
                f"inside caption {max(1, number - 1)}, or a mistyped time.",
            )
        if timing > 1:
            # One line may stand before the times: the number or name of the caption.
            raise PandratorMcpError(
                "validation_error",
                f"Caption {number} has text before its timing line. Look for an empty "
                f"line inside caption {max(1, number - 1)}.",
            )
        parts = [int(value or 0) for value in match.groups()]
        start_ms, end_ms = (
            h * 3600_000 + m * 60_000 + s * 1000 + ms for h, m, s, ms in (parts[:4], parts[4:])
        )
        if end_ms <= start_ms:
            raise PandratorMcpError(
                "validation_error",
                f"Caption {number} does not end after it starts. "
                "Correct its times in the file and import it again.",
            )
        if any(_CAPTION_TIMING.match(line) for line in lines[timing + 1 :]):
            raise PandratorMcpError(
                "validation_error",
                f"Caption {number} has a second timing line. "
                "Put an empty line between the two captions and import the file again.",
            )
        text = "\n".join(lines[timing + 1 :]).strip("\n")
        speaker = None
        if webvtt:
            voice = _VTT_VOICE.match(text)
            if voice:
                speaker = voice.group(1).strip()
                text = (voice.group(2) + (voice.group(3) or "")).strip("\n")
        elif speaker_label:
            labeled = _SRT_SPEAKER.match(text.strip())
            if labeled:
                speaker = labeled.group("speaker").strip()
                text = labeled.group("text").strip()
        if not text.strip():
            raise PandratorMcpError(
                "validation_error",
                f"Caption {number} has no text. Add its text or remove it from the file.",
            )
        captions.append({"start_ms": start_ms, "end_ms": end_ms, "text": text, "speaker": speaker})
    return captions


def _current_source_captions(application: Any, session_id: str) -> str | None:
    """The one current correction, or else transcription; None when there is neither."""

    for role in ("correction", "transcription"):
        listed = application.list_artifacts(session_id=session_id, role=role, limit=100)
        current = [
            item["id"] for item in listed.get("items") or [] if item.get("state") == "current"
        ]
        if len(current) > 1:
            raise PandratorMcpError(
                "validation_error",
                f"This project has {len(current)} current {role} files. Say which one the "
                "captions translate with translation_of_artifact_id.",
                details={"candidates": current},
            )
        if current:
            return current[0]
    return None


def import_subtitles(
    runtime: McpRuntime,
    arguments: ImportSubtitlesInput,
) -> ToolOutcome:
    application = runtime.require_application()
    session_id = arguments.session_id
    stage_key = STAGE_ALIASES.get(arguments.stage, arguments.stage)

    content: str | None = arguments.srt_content
    if not content:
        if not arguments.filename:
            raise PandratorMcpError(
                "validation_error",
                "Either 'srt_content' or 'filename' must be provided.",
            )
        target = runtime.profile
        allowed_roots: list[Path] = []
        if target:
            if target.workspace:
                ws_path = Path(target.workspace).resolve()
                allowed_roots.append(ws_path)
                allowed_roots.append(ws_path / "exports")
            if target.local_output_root:
                allowed_roots.append(Path(target.local_output_root).resolve())
            for root in target.local_source_roots:
                allowed_roots.append(Path(root.path).resolve())

        found: tuple[Path, Path] | None = None  # (approved root, resolved file)
        candidate = Path(arguments.filename)
        for allowed_root in allowed_roots:
            try:
                resolved_candidate = (
                    candidate if candidate.is_absolute() else allowed_root / candidate
                ).resolve(strict=True)
                resolved_candidate.relative_to(allowed_root)
            except (OSError, RuntimeError, ValueError):
                continue
            if resolved_candidate.is_file():
                found = (allowed_root, resolved_candidate)
                break

        if found is None:
            raise PandratorMcpError(
                "not_found",
                f"File '{arguments.filename}' was not found in approved workspace or source roots.",
            )
        content = _read_subtitle_file(*found)

    translation_of = arguments.translation_of_artifact_id
    if translation_of and stage_key != "translation":
        raise PandratorMcpError(
            "validation_error",
            "translation_of_artifact_id is only for importing into the translation stage.",
        )
    if stage_key == "translation" and not translation_of:
        translation_of = _current_source_captions(application, session_id)
    if arguments.filename and not arguments.srt_content:
        if Path(arguments.filename).suffix.lower() not in {".srt", ".vtt"}:
            raise PandratorMcpError("validation_error", "Choose a .srt or .vtt subtitle file.")

    parsed_segments = _parse_exact_captions(content, speaker_label=not translation_of)
    if not parsed_segments:
        raise PandratorMcpError(
            "validation_error",
            "Could not read any subtitle captions from the provided SRT or WebVTT content.",
        )

    linked: dict[str, Any] = (
        {"translation_of_artifact_id": translation_of} if translation_of else {}
    )
    # A file over an existing document replaces it, as the first import does.
    replacing = arguments.expected_revision > 0
    if replacing and not translation_of:
        linked["replace_document"] = True
    before = _artifact_states(application, session_id) if replacing else {}

    def save() -> dict[str, Any]:
        return application.save_subtitle_review(
            session_id,
            stage_key,
            expected_revision=arguments.expected_revision,
            segments=parsed_segments,
            idempotency_key=arguments.idempotency_key,
            **linked,
        )

    try:
        saved = save()
    except PandratorMcpError as error:
        # An older app does not know the field and keeps its earlier rules.
        if not linked.pop("replace_document", False) or "replace_document" not in (
            f"{error} {error.details}"
        ):
            raise
        saved = save()
    after = _artifact_states(application, session_id) if replacing else {}
    own_roles = {stage_key, "tts_optimized" if stage_key == "tts_optimization" else stage_key}
    out_of_date = sorted(
        {
            role
            for artifact_id, (role, state) in after.items()
            if state == "stale"
            and role not in own_roles
            and before.get(artifact_id, ("", ""))[1] == "current"
        }
    )

    return ToolOutcome(
        result={
            "schema_version": "1",
            "session_id": session_id,
            "stage": stage_key,
            "revision": saved.get("revision"),
            "artifact_id": saved.get("artifact_id"),
            "document_id": saved.get("document_id"),
            "captions_read": len(parsed_segments),
            "imported_cues": len(parsed_segments),
            **(
                {
                    "out_of_date": out_of_date,
                    "out_of_date_note": (
                        "Made from the earlier captions and now out of date: "
                        + ", ".join(out_of_date)
                        + "."
                    ),
                }
                if out_of_date
                else {}
            ),
            **(
                {
                    "translation_of_artifact_id": translation_of,
                    "mismatches": saved.get("mismatches"),
                }
                if translation_of
                else {}
            ),
        },
        next_actions=[
            NextAction(
                tool="pandrator_preview_subtitles",
                arguments={"session_id": session_id, "stage": stage_key},
                reason="Review imported subtitles in the session.",
            )
        ],
    )
