"""Which passage failures still stand after a generation run."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import case, func, select, true, union_all
from sqlalchemy.orm import Session

from . import plan_blocks
from .model_base import as_utc
from .models import AudioTake, Job

MAX_REPORTED_IDS = 50
_TAKE_CHUNK_SIZE = 500


def _parse_attempt(attempt_at: Any) -> datetime | None:
    if not attempt_at:
        return None
    try:
        return as_utc(datetime.fromisoformat(str(attempt_at)))
    except (TypeError, ValueError):
        return None


def _stands(
    entry: dict[str, Any],
    block: Any,
    latest_take: datetime | None,
    attempted: datetime | None,
) -> bool:
    if block is None or block.removed:
        return False
    recorded_hash = entry.get("content_hash")
    if recorded_hash is not None and block.content_hash != recorded_hash:
        return False
    if attempted is not None:
        if latest_take is not None and latest_take > attempted:
            return False
        # Beside a kept recording the notice goes as soon as the person deals with the
        # passage. One without a recording stays failed until its content changes or it is
        # recorded: a mark set on it is no answer to the reason.
        if (
            entry.get("kept_previous_take")
            and block.updated_at is not None
            and as_utc(block.updated_at) > attempted
        ):
            return False
    return True


def classify_failures(
    session: Session,
    failed_segments: Any,
    *,
    plan_revision_id: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split a run's failure entries into standing failures and kept earlier takes.

    Both kinds are returned in reading order. A passage that was spoken since
    (by any run), whose take was chosen, whose text was changed, or that was
    left out is in neither list. A failed recording does not change the
    passage's expected revision, so a person editing it is not interrupted.
    """

    if not isinstance(failed_segments, list) or not failed_segments:
        return [], []
    entries = [
        entry for entry in failed_segments
        if isinstance(entry, dict) and isinstance(entry.get("segment_id"), str)
    ]
    if not entries:
        return [], []
    segment_ids = list(dict.fromkeys(str(entry["segment_id"]) for entry in entries))
    blocks = (
        plan_blocks.blocks_in_revision(session, plan_revision_id, segment_ids)
        if plan_revision_id is not None
        else plan_blocks.blocks_by_id(session, segment_ids)
    )
    # One grouped query per 500 passages instead of one query per failure:
    # the run list and summary poll this while generation is running.
    latest_takes: dict[str, datetime] = {}
    for start in range(0, len(segment_ids), _TAKE_CHUNK_SIZE):
        chunk = segment_ids[start : start + _TAKE_CHUNK_SIZE]
        rows = session.execute(
            select(
                AudioTake.generation_segment_id,
                func.max(AudioTake.created_at),
            )
            .where(
                AudioTake.generation_segment_id.in_(chunk),
                AudioTake.status.in_(("completed", "stale")),
                AudioTake.artifact_id.is_not(None),
            )
            .group_by(AudioTake.generation_segment_id)
        ).all()
        for segment_id, created_at in rows:
            if created_at is not None:
                latest_takes[str(segment_id)] = as_utc(created_at)
    failed: list[dict[str, Any]] = []
    kept: list[dict[str, Any]] = []
    for entry in entries:
        segment_id = str(entry["segment_id"])
        block = blocks.get(segment_id)
        if block is None:
            continue
        attempted = _parse_attempt(entry.get("attempt_at"))
        if not _stands(entry, block, latest_takes.get(segment_id), attempted):
            continue
        if block.status == "failed" and not entry.get("kept_previous_take"):
            failed.append(entry)
        elif entry.get("kept_previous_take") and block.status == "completed":
            kept.append(entry)

    def order(entry: dict[str, Any]) -> tuple[int, str]:
        return (
            int(entry.get("ordinal") or 0),
            str(entry.get("segment_id") or ""),
        )

    return sorted(failed, key=order), sorted(kept, key=order)


def receipt_failures(result_json: Any) -> list[Any]:
    """The failed passages a job reports, whichever job ran the generation.

    A generation job reports them itself; a continued workflow reports them in
    the result of its audio stage.
    """

    if not isinstance(result_json, dict):
        return []
    stages = result_json.get("artifacts")
    return [
        entry
        for source in (result_json, *(stages if isinstance(stages, list) else []))
        if isinstance(source, dict) and isinstance(source.get("failed_segments"), list)
        for entry in source["failed_segments"]
    ]


def _receipts_for_passages(session_id: str, wanted: set[str]):
    """Every entry for these passages in the session's receipts, newest first.

    SQLite picks the entries out of the receipts, so no receipt is decoded for
    a passage that was not asked for and there is no limit on their age.
    """

    def entries_of(document: Any, name: str):
        return func.json_each(document, "$.failed_segments").table_valued(
            "value", "type", name=name
        )

    def only_objects(table: Any, value: Any):
        # SQLite's JSON functions stop on a plain text, and a condition in WHERE
        # may be read after the call, so anything else is never handed to them.
        return case((table.c.type == "object", value))

    def select_from(entry: Any, *sources: Any):
        statement = select(
            entry.c.value.label("entry"),
            Job.created_at.label("created_at"),
            Job.id.label("job_id"),
        ).select_from(Job)
        for source in (*sources, entry):
            statement = statement.join(source, true())
        return statement.where(
            Job.session_id == session_id,
            Job.kind.in_(("generation.run", "workflow.continue")),
            only_objects(
                entry, func.json_extract(only_objects(entry, entry.c.value), "$.segment_id")
            ).in_(wanted),
        )

    direct = entries_of(Job.result_json, "direct_entry")
    stage = func.json_each(Job.result_json, "$.artifacts").table_valued(
        "value", "type", name="stage"
    )
    staged = entries_of(only_objects(stage, stage.c.value), "stage_entry")
    receipts = union_all(select_from(direct), select_from(staged, stage)).subquery()
    return select(receipts.c.entry).order_by(
        receipts.c.created_at.desc(), receipts.c.job_id.desc()
    )


def standing_failures_for_segments(
    session: Session,
    session_id: str,
    segment_ids: Sequence[str],
    *,
    plan_revision_id: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Latest standing failure payload by passage for one page of passages."""

    if not segment_ids:
        return {}
    latest: dict[str, dict[str, Any]] = {}
    for value in session.scalars(_receipts_for_passages(session_id, set(segment_ids))):
        entry = json.loads(value)
        latest.setdefault(str(entry["segment_id"]), entry)
    if not latest:
        return {}
    failed, kept = classify_failures(
        session, list(latest.values()), plan_revision_id=plan_revision_id
    )
    return {
        str(entry["segment_id"]): failure_payload(entry)
        for entry in [*failed, *kept]
    }


def failure_message(failed_count: int, ordinals: list[int]) -> str:
    """The sentence about passages that could not be spoken."""

    noun = "passage" if failed_count == 1 else "passages"
    sentence = f"{failed_count} {noun} could not be spoken."
    if 1 <= failed_count <= 5 and ordinals:
        numbers = ", ".join(str(ordinal + 1) for ordinal in ordinals[:failed_count])
        return f"{failed_count} {noun} could not be spoken ({numbers})."
    return sentence


def kept_previous_message(kept_count: int, ordinals: list[int]) -> str:
    """The sentence about new recordings that failed while earlier ones stayed."""

    if kept_count == 1:
        sentence = "The new recording of 1 passage failed"
        kept = "Its earlier recording is kept."
    else:
        sentence = f"The new recordings of {kept_count} passages failed"
        kept = "Their earlier recordings are kept."
    if 1 <= kept_count <= 5 and ordinals:
        numbers = ", ".join(str(ordinal + 1) for ordinal in ordinals[:kept_count])
        return f"{sentence} ({numbers}). {kept}"
    return f"{sentence}. {kept}"


def failure_payload(entry: dict[str, Any]) -> dict[str, Any]:
    """The per-passage answer named by the interface."""

    message = str(entry.get("message") or "").splitlines()
    return {
        "message": (message[0] if message else "")[:500],
        "kind": str(entry.get("reason") or "provider_error"),
        "run_id": str(entry.get("run_id") or ""),
        "kept_previous": bool(entry.get("kept_previous_take")),
    }


def run_failure_fields(
    session: Session,
    failed_segments: Any,
    *,
    plan_revision_id: str | None = None,
    run_status: str | None = None,
    job_error_message: str | None = None,
) -> dict[str, Any]:
    """The run's standing failure counts, ids, ordinals and error sentence."""

    failed_entries, kept_entries = classify_failures(
        session, failed_segments, plan_revision_id=plan_revision_id
    )
    sentences = []
    if failed_entries and run_status == "partial":
        sentences.append(
            failure_message(
                len(failed_entries),
                [int(entry.get("ordinal") or 0) for entry in failed_entries],
            )
        )
    if kept_entries and run_status in {"partial", "completed"}:
        sentences.append(
            kept_previous_message(
                len(kept_entries),
                [int(entry.get("ordinal") or 0) for entry in kept_entries],
            )
        )
    return {
        "failed_count": len(failed_entries),
        "failed_segment_ids": [
            str(entry["segment_id"]) for entry in failed_entries[:MAX_REPORTED_IDS]
        ],
        "failed_ordinals": [
            int(entry.get("ordinal") or 0)
            for entry in failed_entries[:MAX_REPORTED_IDS]
        ],
        "kept_previous_count": len(kept_entries),
        "kept_previous_segment_ids": [
            str(entry["segment_id"]) for entry in kept_entries[:MAX_REPORTED_IDS]
        ],
        "kept_previous_ordinals": [
            int(entry.get("ordinal") or 0)
            for entry in kept_entries[:MAX_REPORTED_IDS]
        ],
        "error_message": (
            " ".join(sentences)
            if sentences
            else job_error_message if run_status == "failed" else None
        ),
    }
