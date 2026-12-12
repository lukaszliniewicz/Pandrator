"""Pinned recast audio and guarded undo in a caller-owned transaction.

Baseline takes are references owned by the recast run, sharing the original
artifact. No media files are copied and historical manifests never follow the
mutable active selection.

Version-2 recast runs store only a compact header in
``GenerationRun.audio_version_json`` and one row per segment in
``generation_audio_version_segments`` so every recorded take performs constant
work without rewriting ``audio_version_json``. Existing version-1 runs stored
wholly inside ``audio_version_json`` remain fully supported for reading,
recording, assembly, comparison exports, and undo.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy import case, func, insert, select, text, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session, defer, object_session

from .generation_run_summary import run_has_audio_version
from .models import (
    Artifact,
    AudioTake,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    Job,
    generation_audio_version_segments_table,
    generation_blocks_table,
    generation_revision_blocks_table,
    new_id,
    utcnow,
)
from .settings_policy import RevisionConflict, stable_hash

_CHUNK_SIZE = 500
_RECAST_VERSIONS = frozenset({1, 2})
_TERMINAL_RUN_STATUSES = frozenset({"completed", "partial", "failed", "canceled"})
_TERMINAL_JOB_STATUSES = frozenset({"succeeded", "failed", "canceled", "interrupted"})


@dataclass(frozen=True, slots=True)
class _UndoTakeRow:
    id: str
    generation_segment_id: str
    generation_run_id: str | None
    artifact_id: str | None
    status: str
    revision: int


def _chunks(items: Sequence[str], size: int = _CHUNK_SIZE) -> Iterator[Sequence[str]]:
    for offset in range(0, len(items), size):
        yield items[offset : offset + size]


def _manifest(run: GenerationRun | None) -> dict[str, Any] | None:
    if run is None:
        return None
    value = run.audio_version_json
    if not isinstance(value, dict) or value.get("kind") != "recast":
        return None
    version = value.get("version")
    if type(version) is int and version in _RECAST_VERSIONS:
        return value
    return None


def is_recast_audio_version(run: GenerationRun | None) -> bool:
    """Return True when ``run`` holds a valid v1 or v2 recast audio-version header."""
    return _manifest(run) is not None


def ensure_recast_audio_version(run: GenerationRun | None) -> bool:
    """Return True for a valid v1/v2 recast run, False for a regular run, or fail closed."""
    if run is None:
        return False
    if not run_has_audio_version(run):
        return False
    if _manifest(run) is not None:
        return True
    raise ValueError("The selected generation run has an invalid audio-version selection.")


def _resolve_session(run: GenerationRun, session: Session | None) -> Session:
    resolved = session if session is not None else object_session(run)
    if resolved is None:
        raise RuntimeError(
            "A database session is required to read a version-2 recast audio version."
        )
    return resolved


def _is_available_artifact_fields(
    take_status: str | None,
    artifact_id: str | None,
    artifact_state: str | None,
    artifact_relative_path: str | None,
) -> bool:
    return bool(
        take_status in {"completed", "stale"}
        and artifact_id
        and artifact_state == "current"
        and artifact_relative_path
    )


def _available_artifact(session: Session, take: AudioTake | None) -> Artifact | None:
    if take is None or not take.artifact_id:
        return None
    artifact = session.get(Artifact, take.artifact_id)
    if artifact is None or not _is_available_artifact_fields(
        take.status, take.artifact_id, artifact.state, artifact.relative_path
    ):
        return None
    return artifact


def _v1_summary(manifest: dict[str, Any]) -> dict[str, Any]:
    targets = set(manifest["target_segment_ids"])
    generated = set(manifest["generated_take_ids"])
    return {
        "kind": "recast",
        "selectors": deepcopy(manifest.get("selectors") or []),
        "target_count": len(targets),
        "generated_count": len(targets & generated),
        "applied_count": len(manifest["applied_take_ids"]),
        "remaining_count": len(targets - generated),
        "undone": bool(manifest.get("undone")),
        "before_available": bool(manifest["before_take_ids"]),
    }


def initialize_audio_version(
    session: Session,
    run: GenerationRun,
    baseline_take_ids: dict[str, str],
    target_segment_ids: list[str],
    selectors: list[dict[str, Any]],
) -> None:
    """Pin the exact chosen baseline before starting a standalone recast."""
    if (
        run.audio_version_json is not None
        or bool(run.has_audio_version)
        or run.output_generation_run_id is not None
    ):
        raise ValueError("Audio versions require a new standalone generation run.")
    if len(set(target_segment_ids)) != len(target_segment_ids):
        raise ValueError("Recast target segments must be unique.")

    # Validate/normalize selector records before flushing or writing any rows.
    normalized_selectors = [
        {"key": item["key"], "label": item["label"]} for item in selectors
    ]

    # Ensure pending caller-created blocks, takes, artifacts, and the run itself
    # are visible to Core batch reads and satisfy foreign-key constraints.
    session.flush()

    all_segment_ids = list(dict.fromkeys([*baseline_take_ids.keys(), *target_segment_ids]))
    listing = generation_revision_blocks_table
    valid_segments: set[str] = set()
    for chunk in _chunks(all_segment_ids):
        valid_segments.update(
            str(block_id)
            for block_id in session.scalars(
                select(listing.c.block_id).where(
                    listing.c.revision_id == run.plan_revision_id,
                    listing.c.block_id.in_(chunk),
                    listing.c.removed.is_(False),
                )
            )
        )

    if any(segment_id not in valid_segments for segment_id in target_segment_ids):
        raise ValueError("Every recast target must belong to this speech plan.")
    if any(segment_id not in valid_segments for segment_id in baseline_take_ids):
        raise ValueError("The selected baseline take is no longer available on this speech plan.")

    baseline_take_id_list = list(dict.fromkeys(baseline_take_ids.values()))
    takes_by_id: dict[str, dict[str, Any]] = {}
    for chunk in _chunks(baseline_take_id_list):
        for row in session.execute(
            select(
                AudioTake.id,
                AudioTake.generation_segment_id,
                AudioTake.artifact_id,
                AudioTake.kind,
                AudioTake.status,
                AudioTake.settings_hash,
                AudioTake.duration_ms,
                Artifact.state.label("artifact_state"),
                Artifact.relative_path.label("artifact_relative_path"),
            )
            .outerjoin(Artifact, Artifact.id == AudioTake.artifact_id)
            .where(AudioTake.id.in_(chunk))
        ).mappings():
            takes_by_id[str(row["id"])] = dict(row)

    sources: list[tuple[str, dict[str, Any]]] = []
    for segment_id, take_id in baseline_take_ids.items():
        source = takes_by_id.get(take_id)
        if (
            source is None
            or source["generation_segment_id"] != segment_id
            or not _is_available_artifact_fields(
                source["status"],
                source["artifact_id"],
                source["artifact_state"],
                source["artifact_relative_path"],
            )
        ):
            raise ValueError(
                "The selected baseline take is no longer available on this speech plan."
            )
        sources.append((segment_id, source))

    now = utcnow()
    before: dict[str, str] = {}
    clone_rows: list[dict[str, Any]] = []
    for segment_id, source in sources:
        clone_id = new_id()
        before[segment_id] = clone_id
        clone_rows.append(
            {
                "id": clone_id,
                "generation_segment_id": segment_id,
                "generation_run_id": run.id,
                "artifact_id": source["artifact_id"],
                "parent_take_id": source["id"],
                "kind": source["kind"],
                "status": source["status"],
                "settings_hash": source["settings_hash"],
                "duration_ms": source["duration_ms"],
                "is_active": False,
                "revision": 1,
                "created_at": now,
            }
        )

    for offset in range(0, len(clone_rows), _CHUNK_SIZE):
        session.execute(insert(AudioTake), clone_rows[offset : offset + _CHUNK_SIZE])

    target_ordinals = {segment_id: idx for idx, segment_id in enumerate(target_segment_ids)}
    segment_rows = [
        {
            "run_id": run.id,
            "segment_id": segment_id,
            "is_target": segment_id in target_ordinals,
            "target_ordinal": target_ordinals.get(segment_id),
            "before_take_id": before.get(segment_id),
            "generated_take_id": None,
            "applied_take_id": None,
            "applied_take_revision": None,
        }
        for segment_id in all_segment_ids
    ]
    for offset in range(0, len(segment_rows), _CHUNK_SIZE):
        session.execute(
            insert(generation_audio_version_segments_table),
            segment_rows[offset : offset + _CHUNK_SIZE],
        )

    run.audio_version_json = {
        "version": 2,
        "kind": "recast",
        "selectors": normalized_selectors,
        "undone": False,
    }
    run.has_audio_version = True


def audio_version_target_segment_ids(
    run: GenerationRun, *, session: Session | None = None
) -> list[str] | None:
    manifest = _manifest(run)
    if manifest is None:
        return None
    if manifest["version"] == 1:
        return list(manifest["target_segment_ids"])
    db_session = _resolve_session(run, session)
    seg_table = generation_audio_version_segments_table
    return [
        str(segment_id)
        for segment_id in db_session.scalars(
            select(seg_table.c.segment_id)
            .where(
                seg_table.c.run_id == run.id,
                seg_table.c.is_target.is_(True),
            )
            .order_by(
                seg_table.c.target_ordinal.is_(None),
                seg_table.c.target_ordinal,
                seg_table.c.segment_id,
            )
        )
    ]


def audio_version_generated_take_ids(
    run: GenerationRun, *, session: Session | None = None
) -> dict[str, str] | None:
    manifest = _manifest(run)
    if manifest is None:
        return None
    if manifest["version"] == 1:
        return dict(manifest["generated_take_ids"])
    db_session = _resolve_session(run, session)
    seg_table = generation_audio_version_segments_table
    rows = db_session.execute(
        select(seg_table.c.segment_id, seg_table.c.generated_take_id).where(
            seg_table.c.run_id == run.id,
            seg_table.c.generated_take_id.is_not(None),
        )
    )
    return {str(segment_id): str(take_id) for segment_id, take_id in rows}


def audio_version_applied_take_ids(
    run: GenerationRun, *, session: Session | None = None
) -> dict[str, str] | None:
    manifest = _manifest(run)
    if manifest is None:
        return None
    if manifest["version"] == 1:
        return dict(manifest["applied_take_ids"])
    db_session = _resolve_session(run, session)
    seg_table = generation_audio_version_segments_table
    rows = db_session.execute(
        select(seg_table.c.segment_id, seg_table.c.applied_take_id).where(
            seg_table.c.run_id == run.id,
            seg_table.c.applied_take_id.is_not(None),
        )
    )
    return {str(segment_id): str(take_id) for segment_id, take_id in rows}


def audio_version_take_ids(
    run: GenerationRun,
    side: str = "after",
    *,
    session: Session | None = None,
    segment_ids: Sequence[str] | None = None,
) -> dict[str, str] | None:
    if side not in {"before", "after"}:
        raise ValueError("Audio version side must be before or after.")
    manifest = _manifest(run)
    if manifest is None:
        return None
    wanted: list[str] | None = None
    if segment_ids is not None:
        wanted = list(dict.fromkeys(str(value) for value in segment_ids))
        if not wanted:
            return {}
    if manifest["version"] == 1:
        source_map = manifest[f"{side}_take_ids"]
        if wanted is None:
            return dict(source_map)
        return {seg_id: source_map[seg_id] for seg_id in wanted if seg_id in source_map}
    db_session = _resolve_session(run, session)
    seg_table = generation_audio_version_segments_table
    take_expr = (
        seg_table.c.before_take_id
        if side == "before"
        else func.coalesce(seg_table.c.generated_take_id, seg_table.c.before_take_id)
    )
    if wanted is None:
        rows = db_session.execute(
            select(seg_table.c.segment_id, take_expr)
            .where(
                seg_table.c.run_id == run.id,
                take_expr.is_not(None),
            )
            .order_by(text("rowid"))
        )
        return {str(segment_id): str(take_id) for segment_id, take_id in rows}
    found: dict[str, str] = {}
    for chunk in _chunks(wanted):
        rows = db_session.execute(
            select(seg_table.c.segment_id, take_expr).where(
                seg_table.c.run_id == run.id,
                seg_table.c.segment_id.in_(chunk),
                take_expr.is_not(None),
            )
        )
        for segment_id, take_id in rows:
            found[str(segment_id)] = str(take_id)
    return {seg_id: found[seg_id] for seg_id in wanted if seg_id in found}


def audio_version_summaries(
    session: Session, runs: Sequence[GenerationRun]
) -> dict[str, dict[str, Any]]:
    """Compute recast summaries for many runs using one chunked GROUP BY query for v2 runs."""
    summaries: dict[str, dict[str, Any]] = {}
    v2_manifests: dict[str, dict[str, Any]] = {}
    for run in runs:
        manifest = _manifest(run)
        if manifest is None:
            continue
        if manifest["version"] == 1:
            summaries[run.id] = _v1_summary(manifest)
        else:
            v2_manifests[run.id] = manifest
    if not v2_manifests:
        return summaries
    seg_table = generation_audio_version_segments_table
    aggregates: dict[str, tuple[int, int, int, bool]] = {}
    for chunk in _chunks(list(v2_manifests.keys())):
        for run_id, target_count, generated_count, applied_count, has_before in session.execute(
            select(
                seg_table.c.run_id,
                func.coalesce(
                    func.sum(case((seg_table.c.is_target.is_(True), 1), else_=0)), 0
                ),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                seg_table.c.is_target.is_(True)
                                & seg_table.c.generated_take_id.is_not(None),
                                1,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ),
                func.coalesce(
                    func.sum(case((seg_table.c.applied_take_id.is_not(None), 1), else_=0)), 0
                ),
                func.coalesce(
                    func.max(case((seg_table.c.before_take_id.is_not(None), 1), else_=0)), 0
                ),
            )
            .where(seg_table.c.run_id.in_(chunk))
            .group_by(seg_table.c.run_id)
        ):
            aggregates[str(run_id)] = (
                int(target_count or 0),
                int(generated_count or 0),
                int(applied_count or 0),
                bool(has_before),
            )
    for run_id, manifest in v2_manifests.items():
        target_count, generated_count, applied_count, before_available = aggregates.get(
            run_id, (0, 0, 0, False)
        )
        summaries[run_id] = {
            "kind": "recast",
            "selectors": deepcopy(manifest.get("selectors") or []),
            "target_count": target_count,
            "generated_count": generated_count,
            "applied_count": applied_count,
            "remaining_count": target_count - generated_count,
            "undone": bool(manifest.get("undone")),
            "before_available": before_available,
        }
    return summaries


def audio_version_summary(
    run: GenerationRun, *, session: Session | None = None
) -> dict[str, Any] | None:
    manifest = _manifest(run)
    if manifest is None:
        return None
    if manifest["version"] == 1:
        return _v1_summary(manifest)
    db_session = _resolve_session(run, session)
    return audio_version_summaries(db_session, [run]).get(run.id)


def record_audio_version_take(
    session: Session,
    run_id: str,
    take: AudioTake,
    applied: bool,
) -> None:
    """Record only this recast executor's output; later executors are ignored."""
    run = session.get(
        GenerationRun,
        run_id,
        options=[defer(GenerationRun.settings_snapshot_json)],
    )
    manifest = _manifest(run)
    if (
        manifest is None
        or run is None
        or run.output_generation_run_id is not None
        or take.generation_run_id != run_id
        or bool(manifest.get("undone"))
        or run.status in {"completed", "partial", "canceled"}
    ):
        return
    job_status = (
        session.scalar(select(Job.status).where(Job.id == run.job_id))
        if run.job_id
        else None
    )
    if (
        (run.status == "failed" and (job_status is None or job_status in _TERMINAL_JOB_STATUSES))
        or (job_status is not None and job_status in _TERMINAL_JOB_STATUSES)
    ):
        return

    segment_id = take.generation_segment_id
    if manifest["version"] == 2:
        seg_table = generation_audio_version_segments_table
        is_target = session.scalar(
            select(seg_table.c.is_target).where(
                seg_table.c.run_id == run_id,
                seg_table.c.segment_id == segment_id,
            )
        )
        if not is_target:
            raise ValueError("The produced take is outside the recast targets.")
        if take.status != "completed" or _available_artifact(session, take) is None:
            raise ValueError("Only successfully published audio belongs in a recast version.")
        session.flush()
        values: dict[str, Any] = {"generated_take_id": take.id}
        if applied:
            values["applied_take_id"] = take.id
            values["applied_take_revision"] = take.revision
        update_result = cast(
            CursorResult[Any],
            session.execute(
                update(seg_table)
                .where(
                    seg_table.c.run_id == run_id,
                    seg_table.c.segment_id == segment_id,
                    seg_table.c.is_target.is_(True),
                )
                .values(**values)
            ),
        )
        if int(update_result.rowcount or 0) != 1:
            raise ValueError("The produced take is outside the recast targets.")
        return

    if segment_id not in manifest["target_segment_ids"]:
        raise ValueError("The produced take is outside the recast targets.")
    if take.status != "completed" or _available_artifact(session, take) is None:
        raise ValueError("Only successfully published audio belongs in a recast version.")
    session.flush()
    value = deepcopy(manifest)
    value["generated_take_ids"][segment_id] = take.id
    value["after_take_ids"][segment_id] = take.id
    if applied:
        value["applied_take_ids"][segment_id] = take.id
        value["applied_take_revisions"][segment_id] = take.revision
    run.audio_version_json = value


def _undo_preview(
    session: Session, run_id: str
) -> tuple[dict[str, Any], list[tuple[str, str | None, int]]]:
    run = session.get(
        GenerationRun,
        run_id,
        options=[defer(GenerationRun.settings_snapshot_json)],
    )
    if run is None:
        raise KeyError(run_id)
    manifest = _manifest(run)
    revision = session.get(GenerationPlanRevision, run.plan_revision_id)
    plan = session.get(GenerationPlan, revision.plan_id) if revision else None
    job_status = (
        session.scalar(select(Job.status).where(Job.id == run.job_id))
        if run.job_id
        else None
    )
    blocked: str | None = None
    if manifest is None:
        blocked = "This generation run has no recast audio version."
    elif (
        run.status not in _TERMINAL_RUN_STATUSES
        or (run.job_id and (job_status is None or job_status not in _TERMINAL_JOB_STATUSES))
    ):
        blocked = "Wait for recast generation to finish before undoing its audio."
    elif plan is None or plan.active_revision_id != run.plan_revision_id:
        blocked = "The active speech plan changed after this recast."

    snapshot: dict[str, Any] = {
        "run_id": run.id,
        "run_status": run.status,
        "job_id": run.job_id,
        "job_status": job_status,
        "plan_id": plan.id if plan else None,
        "active_revision_id": plan.active_revision_id if plan else None,
        "plan_revision_id": run.plan_revision_id,
        "manifest": manifest,
        "segments": [],
    }
    updates: list[tuple[str, str | None, int]] = []

    applied_entries: list[tuple[str, str, int | None, str | None]] = []
    if manifest and not manifest.get("undone"):
        if manifest["version"] == 1:
            applied_revisions_map = manifest.get("applied_take_revisions") or {}
            before_map = manifest.get("before_take_ids") or {}
            applied_entries = [
                (
                    seg_id,
                    applied_id,
                    applied_revisions_map.get(seg_id),
                    before_map.get(seg_id),
                )
                for seg_id, applied_id in sorted(manifest["applied_take_ids"].items())
            ]
        else:
            seg_table = generation_audio_version_segments_table
            rows = session.execute(
                select(
                    seg_table.c.segment_id,
                    seg_table.c.applied_take_id,
                    seg_table.c.applied_take_revision,
                    seg_table.c.before_take_id,
                )
                .where(
                    seg_table.c.run_id == run.id,
                    seg_table.c.applied_take_id.is_not(None),
                )
                .order_by(seg_table.c.segment_id)
            ).all()
            applied_entries = [
                (
                    str(seg_id),
                    str(applied_id),
                    int(applied_rev) if applied_rev is not None else None,
                    str(before_id) if before_id is not None else None,
                )
                for seg_id, applied_id, applied_rev, before_id in rows
            ]
            snapshot["applied"] = [
                {
                    "segment_id": seg_id,
                    "applied_take_id": applied_id,
                    "applied_take_revision": applied_rev,
                    "before_take_id": before_id,
                }
                for seg_id, applied_id, applied_rev, before_id in applied_entries
            ]

    if applied_entries:
        applied_segment_ids = [entry[0] for entry in applied_entries]
        baseline_ids = list(
            dict.fromkeys(entry[3] for entry in applied_entries if entry[3] is not None)
        )

        # The preview reports the recast run's own listing: comparing the
        # block with the active revision's row would call every shared block
        # another revision's.
        listing = generation_revision_blocks_table
        blocks = generation_blocks_table
        segments_by_id: dict[str, tuple[int, str, bool]] = {}
        for chunk in _chunks(applied_segment_ids):
            for seg_id, seg_rev, plan_rev_id, removed in session.execute(
                select(
                    listing.c.block_id,
                    blocks.c.revision,
                    listing.c.revision_id,
                    listing.c.removed,
                )
                .select_from(listing.join(blocks, blocks.c.id == listing.c.block_id))
                .where(
                    listing.c.revision_id == run.plan_revision_id,
                    listing.c.block_id.in_(chunk),
                )
            ):
                segments_by_id[str(seg_id)] = (int(seg_rev), str(plan_rev_id), bool(removed))

        take_columns = (
            AudioTake.id,
            AudioTake.generation_segment_id,
            AudioTake.generation_run_id,
            AudioTake.artifact_id,
            AudioTake.status,
            AudioTake.revision,
        )
        active_by_segment: dict[str, list[_UndoTakeRow]] = {}
        for chunk in _chunks(applied_segment_ids):
            for tid, seg_id, take_run_id, art_id, status, rev in session.execute(
                select(*take_columns).where(
                    AudioTake.generation_segment_id.in_(chunk),
                    AudioTake.is_active.is_(True),
                )
            ):
                active_by_segment.setdefault(str(seg_id), []).append(
                    _UndoTakeRow(
                        id=str(tid),
                        generation_segment_id=str(seg_id),
                        generation_run_id=str(take_run_id) if take_run_id is not None else None,
                        artifact_id=str(art_id) if art_id is not None else None,
                        status=str(status),
                        revision=int(rev),
                    )
                )

        baselines_by_id: dict[str, _UndoTakeRow] = {}
        for chunk in _chunks(baseline_ids):
            for tid, seg_id, take_run_id, art_id, status, rev in session.execute(
                select(*take_columns).where(AudioTake.id.in_(chunk))
            ):
                baselines_by_id[str(tid)] = _UndoTakeRow(
                    id=str(tid),
                    generation_segment_id=str(seg_id),
                    generation_run_id=str(take_run_id) if take_run_id is not None else None,
                    artifact_id=str(art_id) if art_id is not None else None,
                    status=str(status),
                    revision=int(rev),
                )

        artifact_ids_set: set[str] = set()
        for takes in active_by_segment.values():
            for take in takes:
                if take.artifact_id:
                    artifact_ids_set.add(take.artifact_id)
        for take in baselines_by_id.values():
            if take.artifact_id:
                artifact_ids_set.add(take.artifact_id)

        artifacts_by_id: dict[str, tuple[str, str | None]] = {}
        for chunk in _chunks(sorted(artifact_ids_set)):
            for art_id, state, rel_path in session.execute(
                select(Artifact.id, Artifact.state, Artifact.relative_path).where(
                    Artifact.id.in_(chunk)
                )
            ):
                artifacts_by_id[str(art_id)] = (str(state), rel_path)

        for segment_id, applied_id, applied_rev, baseline_id in applied_entries:
            seg_info = segments_by_id.get(segment_id)
            active = active_by_segment.get(segment_id, [])
            baseline = baselines_by_id.get(baseline_id) if baseline_id else None
            baseline_art = (
                artifacts_by_id.get(baseline.artifact_id)
                if baseline and baseline.artifact_id
                else None
            )
            active_evidence = []
            for take in sorted(active, key=lambda item: item.id):
                active_art = (
                    artifacts_by_id.get(take.artifact_id) if take.artifact_id else None
                )
                active_evidence.append(
                    {
                        "id": take.id,
                        "revision": take.revision,
                        "artifact_id": take.artifact_id,
                        "status": take.status,
                        "artifact_state": active_art[0] if active_art else None,
                    }
                )
            snapshot["segments"].append(
                {
                    "id": segment_id,
                    "revision": seg_info[0] if seg_info else None,
                    "plan_revision_id": seg_info[1] if seg_info else None,
                    "removed": seg_info[2] if seg_info else None,
                    "active": active_evidence,
                    "baseline_id": baseline_id,
                    "baseline_revision": baseline.revision if baseline else None,
                    "baseline_artifact_id": (
                        baseline.artifact_id if baseline and baseline_art else None
                    ),
                    "baseline_artifact_state": baseline_art[0] if baseline_art else None,
                    "baseline_artifact_path": baseline_art[1] if baseline_art else None,
                    "baseline_status": baseline.status if baseline else None,
                }
            )
            selected = active[0] if len(active) == 1 else None
            if (
                seg_info is None
                or seg_info[2]
                or seg_info[1] != run.plan_revision_id
                or selected is None
                or selected.id != applied_id
                or selected.revision != applied_rev
            ):
                blocked = (
                    blocked
                    or "Audio selection changed after this recast; undo would replace a manual choice."
                )
            elif baseline_id is None:
                updates.append((segment_id, None, seg_info[0]))
            elif (
                baseline is None
                or baseline.generation_segment_id != segment_id
                or baseline.generation_run_id != run.id
                or not _is_available_artifact_fields(
                    baseline.status,
                    baseline.artifact_id,
                    baseline_art[0] if baseline_art else None,
                    baseline_art[1] if baseline_art else None,
                )
            ):
                blocked = blocked or "The baseline audio is no longer available."
            else:
                updates.append((segment_id, baseline.id, seg_info[0]))

    return {
        "generation_run_id": run.id,
        "speech_plan_revision_id": run.plan_revision_id,
        "selection_hash": stable_hash(snapshot),
        "restore_count": len(updates) if blocked is None else 0,
        "blocked_reason": blocked,
    }, updates


def preview_audio_version_undo(session: Session, run_id: str) -> dict[str, Any]:
    return _undo_preview(session, run_id)[0]


def audio_version_undo_updates(
    session: Session, run_id: str, expected_selection_hash: str
) -> list[tuple[str, str | None, int]]:
    """Recheck the preview before selections are restored in this transaction."""
    preview, updates = _undo_preview(session, run_id)
    if preview["blocked_reason"]:
        raise RevisionConflict(preview["blocked_reason"])
    if preview["selection_hash"] != expected_selection_hash:
        raise RevisionConflict(
            "The audio selection changed after the undo preview. Refresh and try again."
        )
    return updates


def mark_audio_version_undone(session: Session, run_id: str) -> None:
    """Call after applying every guarded selection update in the same transaction."""
    run = session.get(
        GenerationRun,
        run_id,
        options=[defer(GenerationRun.settings_snapshot_json)],
    )
    if run is None:
        raise KeyError(run_id)
    manifest = _manifest(run)
    if manifest is None:
        raise ValueError("This generation run has no recast audio version.")
    value = deepcopy(manifest)
    value["undone"] = True
    run.audio_version_json = value
    run.updated_at = utcnow()
