"""Database-only generation-run history reads and payload projections."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from typing import Any, TypedDict, overload

from sqlalchemy import JSON, Select, func, select
from sqlalchemy.orm import Session, defer
from sqlalchemy.orm.attributes import set_committed_value

from pandrator.logic.dubbing.repair_markers import (
    EARLY_REPAIR_MARKER_KEY,
    EARLY_REPAIR_REASON,
    MIXED_REASON,
    REGROUP_MARKER_KEY,
    REGROUP_REASON,
)

from .access.current_session_policy import require_current_session_access
from .database import Database
from .generation_run_history import (
    GenerationRunHistory,
    build_generation_run_history,
)
from .models import (
    AudioTake,
    GenerationPlanRevision,
    GenerationRun,
    Job,
    OutputAssembly,
    SessionRecord,
    UsageEvent,
    utcnow,
)
from .repair_continuation import (
    REPAIR_RECEIPT_KEYS,
    continuation_refusal,
    interrupted_repair_pass,
    pass_receipt,
)

COMPACT_ASSEMBLY_FIELDS = (
    "id", "session_id", "generation_run_id", "audio_version_side", "job_id",
    "artifact_id", "status", "progress", "progress_detail", "settings_hash",
    "error_message", "created_at", "updated_at",
)
# The only run-snapshot keys the history payload path reads: the label, the
# repair and regroup markers and the second-pass selection. The compact list
# loads just these, extracted in SQL. Their readers are `_run_label`,
# `_run_payload`, `_timing_repair_payload`,
# `generation_run_history._repair_marker` and
# `passage_regroup.select_second_pass`; a key any of them starts to read must
# be added here, or the compact view diverges from the full one.
COMPACT_RUN_SNAPSHOT_KEYS = (
    "tts", "rvc", "selected_segment_override", "audio",
    "generation_selection_scope", "completes_generation_run_id",
    EARLY_REPAIR_MARKER_KEY, REGROUP_MARKER_KEY,
)


def _select_narrow_runs(query: Select[Any], session: Session) -> list[GenerationRun]:
    """Run a ``select(GenerationRun)`` loading only the compact snapshot keys.

    The whole snapshot column is never fetched or decoded. Narrowed values are
    set as committed state, so they are never dirty: a session that commits
    on exit, as ``list_runs`` without a limit does, writes nothing back. They
    must not leave the session that loaded them.

    A key that is absent or JSON ``null`` comes back absent, and values come
    from SQLite's extract rather than ``json.loads``. Both are equivalent for
    the stored keys, which hold objects or strings, because every reader uses
    ``.get``, truthiness or ``isinstance``. The extract differs only in cases
    no writer produces: a snapshot that is not a JSON object narrows to
    ``{}``, a top-level ``NaN`` reads as ``null`` and an integer beyond 64 bits
    as a float.
    """
    narrow = query.add_columns(
        _snapshot_values(COMPACT_RUN_SNAPSHOT_KEYS).label("snapshot_keys")
    ).options(defer(GenerationRun.settings_snapshot_json, raiseload=True))
    runs: list[GenerationRun] = []
    for row in session.execute(narrow):
        run = row[0]
        values = row[1] if isinstance(row[1], list) else [None] * len(COMPACT_RUN_SNAPSHOT_KEYS)
        set_committed_value(
            run,
            "settings_snapshot_json",
            {
                key: value
                for key, value in zip(COMPACT_RUN_SNAPSHOT_KEYS, values, strict=True)
                if value is not None
            },
        )
        runs.append(run)
    return runs


def _snapshot_values(keys: Sequence[str]):
    """Extract several top-level snapshot keys with one parse of the column.

    A run snapshot averages hundreds of kilobytes; each separate
    ``json_extract`` parses the whole value again. With several paths SQLite
    returns one JSON array, ``null`` for an absent key, which the JSON type
    decodes to a list in key order.
    """
    return func.json_extract(
        GenerationRun.settings_snapshot_json,
        *(f'$."{key}"' for key in keys),
        type_=JSON,
    )


def _select_narrow_assemblies(query: Select[Any], session: Session) -> list[OutputAssembly]:
    """Run a ``select(OutputAssembly)`` loading only ``audio_version_side``."""
    narrow = query.add_columns(
        OutputAssembly.settings_json["audio_version_side"].label("audio_version_side"),
        # The side keys the versions map, so an explicit JSON null (keyed None)
        # must stay distinct from an absent side (keyed "after").
        func.json_type(OutputAssembly.settings_json, "$.audio_version_side").label(
            "audio_version_side_type"
        ),
    ).options(defer(OutputAssembly.settings_json, raiseload=True))
    assemblies: list[OutputAssembly] = []
    for row in session.execute(narrow):
        assembly = row[0]
        side, side_type = row[1], row[2]
        set_committed_value(
            assembly,
            "settings_json",
            {} if side_type is None else {"audio_version_side": side},
        )
        assemblies.append(assembly)
    return assemblies


#: Regroup statuses that inspected no group at all. Each carries an explicit
#: reason in the receipt; the fallback keeps older receipts readable.
# What a run is while somebody waits for it.
_WORKING = frozenset({"queued", "running", "pausing", "pause_requested", "cancel_requested"})

_REGROUP_SKIP_REASONS = {
    "skipped_no_source_run": "no_source_run",
    "skipped_active_plan_changed": "active_plan_changed",
    "skipped_invalid_regroup_settings": "invalid_regroup_settings",
    "skipped_not_passage_mode": "not_passage_mode",
    "skipped_first_pass_evidence_missing": "first_pass_evidence_missing",
    "edited_source_cuts_unknown": "edited_source_cuts_unknown",
}


@dataclass(frozen=True)
class _RegroupReceiptOutcome:
    """Status, skip reason and pass completion proven by a regroup receipt."""

    status: str
    reason: str | None = None
    completed: bool | None = None


def _regroup_receipt_outcome(
    receipt: dict[str, Any],
) -> _RegroupReceiptOutcome | None:
    """Return the outcome a regroup receipt proves, or ``None`` if not regroup.

    Regroup receipts carry no repair counters, so a pass whose groups were all
    rejected used to read as a completed check with zero merged groups.
    ``regrouped_groups``/``regroup_attempted_groups`` are the authoritative
    evidence; a completed pass that merged some groups keeps the existing
    completed status even when other groups were rejected.

    A receipt whose ``regroup_completed`` is ``False`` describes a pass that
    broke out before examining every selected group (stop, changed plan or take
    selection, unexpected failure). That is ``partial``, never a rejection and
    never a completed check, even when no group was merged. Statuses that
    inspected no group project ``skipped`` with their explicit reason.
    """

    if any(key in receipt for key in REPAIR_RECEIPT_KEYS):
        return None
    regroup_status = receipt.get("regroup_status")
    if not isinstance(regroup_status, str):
        if "regrouped_groups" not in receipt:
            return None
        regroup_status = "completed"
    completed = receipt.get("regroup_completed")
    if not isinstance(completed, bool):
        completed = None
    if regroup_status == "failed":
        return _RegroupReceiptOutcome("failed", completed=completed)
    skip_reason = _REGROUP_SKIP_REASONS.get(regroup_status)
    if skip_reason is not None:
        reported = receipt.get("regroup_reason")
        return _RegroupReceiptOutcome(
            "skipped",
            reason=reported if isinstance(reported, str) and reported else skip_reason,
            completed=completed,
        )
    if regroup_status not in {"completed", "no_eligible_groups"}:
        # Replays (already_attempted) and unknown legacy values never claimed
        # to inspect anything; keep the established completed projection
        # instead of inventing a check.
        return _RegroupReceiptOutcome("completed", completed=completed)
    if completed is False:
        # The pass stopped before every selected group was examined. A zero
        # merged count is an interruption, not proof that merges were rejected.
        return _RegroupReceiptOutcome("partial", completed=False)
    regrouped = receipt.get("regrouped_groups")
    attempted_groups = receipt.get("regroup_attempted_groups")
    if type(regrouped) is not int or type(attempted_groups) is not int:
        return _RegroupReceiptOutcome("completed", completed=completed)
    if attempted_groups > 0:
        return _RegroupReceiptOutcome(
            "rejected" if regrouped == 0 else "completed", completed=completed
        )
    return _RegroupReceiptOutcome("no_effect", completed=completed)


def _legacy_attempted_blocks(
    history: GenerationRunHistory,
    attempt_children: Sequence[Any],
    repaired: int,
    rejected_attempts: int,
) -> int:
    """Count attempted source blocks for receipts predating the counter.

    Legacy splits could stage more than one child run for a single source
    block, so counting children overstated attempts and marked a fully applied
    pass as partial. Prefer the persisted source ordinal. Without ordinal
    evidence this is a documented best-effort count: applied blocks come from
    the authoritative ``repaired_blocks`` value (or applied children when the
    receipt predates it), and each non-applied child counts once. Ordinal-less
    applied duplicates cannot be distinguished from distinct accepted blocks,
    so the function never guesses them into extra attempts; status stays based
    on the authoritative applied count.
    """

    ordinals: set[int] = set()
    unattributed_rejections = 0
    for child in attempt_children:
        operation = history.repair_operations.get(str(child.id), {})
        ordinal = operation.get("source_block_ordinal")
        if type(ordinal) is int:
            ordinals.add(ordinal)
        elif str(operation.get("repair_status") or "") in {
            "not_applied",
            "failed",
            "stopped",
        }:
            # An unattributed non-applied child cannot belong to an applied
            # split, so it is its own rejected attempt.
            unattributed_rejections += 1
    if ordinals:
        return len(ordinals) + unattributed_rejections
    return repaired + rejected_attempts


def project_generation_run(payload: dict[str, Any], *, view: str = "full") -> dict[str, Any]:
    """Opt-in transport projection; stored admission receipts remain full."""
    if view not in {"full", "compact"}:
        raise ValueError("Generation run view must be full or compact.")
    if view == "full":
        return payload
    result = {key: value for key, value in payload.items() if key != "settings_snapshot"}
    # A compact run carries only the three short speech labels the take list
    # needs, under its own key: the page reads settings_snapshot as a sign that
    # the run was loaded in full.
    snapshot = payload.get("settings_snapshot")
    if isinstance(snapshot, dict):
        tts = snapshot.get("tts")
        if isinstance(tts, dict):
            labels = {
                key: tts[key]
                for key in ("service", "model", "voice")
                if isinstance(tts.get(key), str)
            }
            if labels:
                result["speech_settings"] = labels
    # Assembly settings contain the full pinned take manifest. Removing only
    # the run snapshot leaves that manifest duplicated in every compact run.
    def assembly_summary(value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        return {key: value[key] for key in COMPACT_ASSEMBLY_FIELDS if key in value}

    if "assembly" in result:
        result["assembly"] = assembly_summary(result["assembly"])
    if isinstance(result.get("audio_version_assemblies"), dict):
        result["audio_version_assemblies"] = {
            side: assembly_summary(value)
            for side, value in result["audio_version_assemblies"].items()
        }
    return result


@dataclass(frozen=True)
class _RunHistoryIndex:
    id: str
    session_id: str
    plan_revision_id: str
    source_generation_run_id: str | None
    output_generation_run_id: str | None
    sequence_number: int
    operation: str
    status: str
    created_at: datetime
    settings_snapshot_json: dict[str, str | None]


@dataclass(frozen=True)
class _RevisionHistoryIndex:
    operation_json: object


class RepairHistoryContext(TypedDict):
    """Inputs required by logical usage and optional repair projections."""

    workflow_kind: str | None
    runs: list[GenerationRun]
    usage_by_run_id: dict[str, list[UsageEvent]]


class RunHistoryContext(RepairHistoryContext):
    """Batched inputs for a session's full generation-run history."""

    runs_by_id: dict[str, GenerationRun]
    histories: dict[str, GenerationRunHistory]
    jobs_by_id: dict[str, Job]
    repair_jobs_by_root: dict[str, list[Job]]
    blocking_jobs: list[Job]
    assemblies_by_run_id: dict[str, OutputAssembly]
    assembly_versions_by_run_id: dict[str, dict[str, OutputAssembly]]
    take_counts: dict[str, int]
    visible_sequences: dict[str, int]


class GenerationHistoryReader:
    """Load run history and project job and repair state with only a database."""

    def __init__(self, database: Database):
        self.database = database

    @staticmethod
    def _run_label(
        run: GenerationRun,
        *,
        display_sequence: int | None = None,
        parent_label: str | None = None,
        repair_number: int | None = None,
    ) -> str:
        if parent_label is not None and repair_number is not None:
            return f"{parent_label} · Timing repair {repair_number}"
        snapshot = dict(run.settings_snapshot_json or {})
        tts = dict(snapshot.get("tts") or {})
        rvc = dict(snapshot.get("rvc") or {})
        details = []
        for value in (
            tts.get("service") or tts.get("tts_service") or tts.get("backend"),
            tts.get("model") or tts.get("xtts_model"),
            tts.get("voice") or tts.get("voice_name"),
        ):
            normalized = str(value or "").strip()
            if normalized and normalized.lower() not in {
                item.lower() for item in details
            }:
                details.append(normalized)
        if run.operation == "rvc":
            model = str(rvc.get("model") or rvc.get("rvc_model") or "").strip()
            details.append(f"RVC {model}".strip())
        if not details:
            details.append("Speech generation")
        sequence = (
            display_sequence
            if display_sequence is not None
            else run.sequence_number
        )
        return f"Run {sequence}: " + " · ".join(details)

    @staticmethod
    def _run_history_active(run: GenerationRun, job: Job | None) -> bool:
        return bool(
            run.status in {"queued", "running", "pausing", "pause_requested", "cancel_requested"}
            or (
                job is not None
                and job.status in {"queued", "running", "cancel_requested"}
            )
        )

    @staticmethod
    def _job_attempt_order(job: Job) -> tuple[Any, str]:
        return (getattr(job, "created_at", None), str(getattr(job, "id", "") or ""))

    @staticmethod
    def _repair_job_is_stale(
        root: GenerationRun, root_job: Job | None, repair_job: Job | None
    ) -> bool:
        """Return whether a newer generation attempt superseded this repair.

        A post-run repair is requested against an already completed root. If
        that root is paused and then resumed, the new ``generation.run`` job
        owns the next attempt; a canceled repair from the earlier attempt must
        not keep reporting ``stopped`` over the resumed generation's result.
        """

        if root_job is None or repair_job is None:
            return False
        if getattr(root_job, "kind", None) != "generation.run":
            return False
        payload = (
            root_job.payload_json
            if isinstance(root_job.payload_json, dict)
            else {}
        )
        if str(payload.get("generation_run_id") or "") != str(root.id):
            return False
        repair_order = GenerationHistoryReader._job_attempt_order(repair_job)
        root_order = GenerationHistoryReader._job_attempt_order(root_job)
        return repair_order < root_order

    @staticmethod
    def _repair_attempt_children(
        history: GenerationRunHistory,
        root_job: Job | None,
        repair_job: Job | None,
    ) -> tuple[Any, ...]:
        """Return only the children owned by the currently governing attempt."""

        children = history.repair_children
        if repair_job is not None:
            return tuple(
                child
                for child in children
                if getattr(child, "job_id", None) == repair_job.id
            )
        if root_job is None:
            return children
        governing_id = getattr(root_job, "id", None)
        if governing_id is None:
            return children
        matching = tuple(
            child
            for child in children
            if getattr(child, "job_id", None) == governing_id
        )
        if matching:
            return matching
        # Legacy inline repairs may not have stamped a job ID. Do not fall
        # back to children owned by an earlier, superseded repair job.
        return tuple(
            child
            for child in children
            if getattr(child, "job_id", None) is None
        )

    def _run_history_context(
        self,
        session: Session,
        session_id: str,
        runs: list[GenerationRun] | None = None,
        *,
        narrow: bool = False,
    ) -> RunHistoryContext:
        """Load one session's run history and projection inputs in batches.

        ``narrow`` loads run snapshots and assembly settings as only the keys
        the compact projection reads, as unmodified committed state; the
        context must not outlive the session.
        """

        if runs is None:
            runs_query = (
                select(GenerationRun)
                .where(GenerationRun.session_id == session_id)
                .order_by(
                    GenerationRun.sequence_number.desc(),
                    GenerationRun.created_at.desc(),
                )
            )
            runs = (
                _select_narrow_runs(runs_query, session)
                if narrow
                else list(session.scalars(runs_query).all())
            )
        run_by_id = {run.id: run for run in runs}
        revision_ids = {run.plan_revision_id for run in runs if run.plan_revision_id}
        revisions = (
            list(
                session.scalars(
                    select(GenerationPlanRevision).where(
                        GenerationPlanRevision.id.in_(revision_ids)
                    )
                ).all()
            )
            if revision_ids
            else []
        )
        revision_by_id = {revision.id: revision for revision in revisions}
        histories = build_generation_run_history(runs, revision_by_id)

        job_ids = {run.job_id for run in runs if run.job_id}
        # A post-run repair job has no child run until one is staged, so its
        # job ID is not reachable through GenerationRun.job_id. Load every
        # repair job for the session in the same query: an explicit request is
        # admitted even when the run's frozen settings disable that pass.
        jobs = list(
            session.scalars(
                select(Job).where(
                    Job.id.in_(job_ids)
                    | (
                        (Job.session_id == session_id)
                        & (Job.kind == "generation.repair-existing")
                    )
                )
            ).all()
        )
        job_by_id = {job.id: job for job in jobs}
        repair_jobs_by_root: dict[str, list[Job]] = {}
        for repair_job in jobs:
            if repair_job.kind != "generation.repair-existing":
                continue
            payload = (
                repair_job.payload_json
                if isinstance(repair_job.payload_json, dict)
                else {}
            )
            root_id = str(payload.get("generation_run_id") or "")
            if root_id:
                repair_jobs_by_root.setdefault(root_id, []).append(repair_job)
        blocking_jobs: list[Job] = (
            list(
                session.scalars(
                    select(Job)
                    .where(
                        Job.session_id == session_id,
                        Job.status == "running",
                        Job.lease_expires_at > utcnow(),
                    )
                    .order_by(Job.created_at)
                    .limit(2)
                ).all()
            )
            if any(job.status == "queued" for job in jobs)
            else []
        )

        output_run_ids = {
            run.output_generation_run_id
            for run in runs
            if run.output_generation_run_id and run.output_generation_run_id in run_by_id
        }
        output_run_ids.update(run.id for run in runs)

        assemblies = []
        if output_run_ids:
            # Rank thin identity rows before hydrating settings and job inputs.
            # Only the latest attempt for each output owner is projected.
            ranked_assemblies = (
                select(
                    OutputAssembly.id,
                    func.row_number().over(
                        partition_by=(OutputAssembly.generation_run_id, func.coalesce(OutputAssembly.settings_json["audio_version_side"].as_string(), "after")),
                        order_by=OutputAssembly.created_at.desc(),
                    ).label("position"),
                )
                .where(OutputAssembly.generation_run_id.in_(output_run_ids))
                .subquery()
            )
            assemblies_query = (
                select(OutputAssembly)
                .where(OutputAssembly.id.in_(
                    select(ranked_assemblies.c.id)
                    .where(ranked_assemblies.c.position == 1)
                ))
                .order_by(OutputAssembly.created_at.desc())
            )
            assemblies = (
                _select_narrow_assemblies(assemblies_query, session)
                if narrow
                else list(session.scalars(assemblies_query).all())
            )
        assembly_by_run_id: dict[str, OutputAssembly] = {}
        assembly_versions_by_run_id: dict[str, dict[str, OutputAssembly]] = {}
        for assembly in assemblies:
            if assembly.generation_run_id is not None:
                assembly_by_run_id.setdefault(assembly.generation_run_id, assembly)
                assembly_versions_by_run_id.setdefault(assembly.generation_run_id, {})[(assembly.settings_json or {}).get("audio_version_side", "after")] = assembly

        assembly_job_ids = {
            assembly.job_id
            for assembly in assemblies
            if assembly.job_id and assembly.job_id not in job_by_id
        }
        if assembly_job_ids:
            assembly_jobs = session.scalars(
                select(Job).where(Job.id.in_(assembly_job_ids))
            ).all()
            job_by_id.update((job.id, job) for job in assembly_jobs)

        take_counts: dict[str, int] = {}
        if output_run_ids:
            for generation_run_id, count in session.execute(
                # count(*) equals count(id) for the primary key and is
                # answered from the generation_run_id index alone.
                select(AudioTake.generation_run_id, func.count())
                .where(AudioTake.generation_run_id.in_(output_run_ids))
                .group_by(AudioTake.generation_run_id)
            ):
                if generation_run_id is not None:
                    take_counts[generation_run_id] = int(count)

        usage_by_run_id: dict[str, list[UsageEvent]] = {}
        if output_run_ids:
            usage_events = list(
                session.scalars(
                    select(UsageEvent).where(
                        UsageEvent.generation_run_id.in_(output_run_ids)
                    )
                ).all()
            )
            for event in usage_events:
                if event.generation_run_id is not None:
                    usage_by_run_id.setdefault(event.generation_run_id, []).append(event)

        visible_sequences = self._visible_run_sequences(runs, histories)
        return {
            "workflow_kind": getattr(session.get(SessionRecord, session_id), "workflow_kind", None),
            "runs": runs,
            "runs_by_id": run_by_id,
            "histories": histories,
            "jobs_by_id": job_by_id,
            "repair_jobs_by_root": repair_jobs_by_root,
            "blocking_jobs": blocking_jobs,
            "assemblies_by_run_id": assembly_by_run_id,
            "assembly_versions_by_run_id": assembly_versions_by_run_id,
            "take_counts": take_counts,
            "usage_by_run_id": usage_by_run_id,
            "visible_sequences": visible_sequences,
        }

    @staticmethod
    def _visible_run_sequences(
        runs: Sequence[GenerationRun | _RunHistoryIndex],
        histories: dict[str, GenerationRunHistory],
    ) -> dict[str, int]:
        visible_runs = [
            run
            for run in runs
            if run.output_generation_run_id is None
            and not histories[run.id].is_repair_child(run.id)
        ]
        visible_runs.sort(
            key=lambda item: (
                int(item.sequence_number or 0),
                str(item.created_at or ""),
                str(item.id),
            )
        )
        return {
            run.id: index for index, run in enumerate(visible_runs, start=1)
        }

    @staticmethod
    def _history_index(
        session: Session,
        session_id: str,
    ) -> tuple[list[_RunHistoryIndex], dict[str, _RevisionHistoryIndex]]:
        """Read ancestry columns without hydrating historical payloads."""
        # Both markers in one read of the snapshot; a marker counts only when
        # it is a JSON string, as ``json_type(...) = 'text'`` required.
        markers = _snapshot_values((EARLY_REPAIR_MARKER_KEY, REGROUP_MARKER_KEY)).label(
            "history_markers"
        )
        rows = session.execute(
            select(
                GenerationRun.id,
                GenerationRun.session_id,
                GenerationRun.plan_revision_id,
                GenerationRun.source_generation_run_id,
                GenerationRun.output_generation_run_id,
                GenerationRun.sequence_number,
                GenerationRun.operation,
                GenerationRun.status,
                GenerationRun.created_at,
                markers,
                GenerationPlanRevision.operation_json,
            )
            .outerjoin(
                GenerationPlanRevision,
                GenerationPlanRevision.id == GenerationRun.plan_revision_id,
            )
            .where(GenerationRun.session_id == session_id)
            .order_by(
                GenerationRun.sequence_number.desc(),
                GenerationRun.created_at.desc(),
            )
        )
        runs: list[_RunHistoryIndex] = []
        revisions: dict[str, _RevisionHistoryIndex] = {}
        for row in rows:
            marker_values: object = row[9]
            early_value, regroup_value = (
                marker_values if isinstance(marker_values, list) else (None, None)
            )
            run = _RunHistoryIndex(
                id=row[0],
                session_id=row[1],
                plan_revision_id=row[2],
                source_generation_run_id=row[3],
                output_generation_run_id=row[4],
                sequence_number=row[5],
                operation=row[6],
                status=row[7],
                created_at=row[8],
                settings_snapshot_json={
                    EARLY_REPAIR_MARKER_KEY: early_value if isinstance(early_value, str) else None,
                    REGROUP_MARKER_KEY: regroup_value if isinstance(regroup_value, str) else None,
                },
            )
            operation: object = row[10]
            runs.append(run)
            revisions[run.plan_revision_id] = _RevisionHistoryIndex(operation)
        return runs, revisions

    def _selected_run_context(
        self,
        session: Session,
        session_id: str,
        *,
        run_ids: Collection[str] | None = None,
        include_repairs: bool = True,
        limit: int | None = None,
        latest: bool = False,
        narrow: bool = False,
    ) -> tuple[RunHistoryContext | None, list[GenerationRun]]:
        index_runs, revisions = self._history_index(session, session_id)
        histories = build_generation_run_history(index_runs, revisions)
        if run_ids is not None:
            # An explicit set of runs is the whole selection, in index order;
            # the repair filter, the limit and the latest run do not apply.
            wanted = set(run_ids)
            selected = [run for run in index_runs if run.id in wanted]
        elif latest:
            active_grouped = next(
                (
                    candidate
                    for candidate in index_runs
                    if candidate.output_generation_run_id
                    and candidate.status in _WORKING
                ),
                None,
            )
            run = active_grouped or next(
                (
                    candidate
                    for candidate in index_runs
                    if candidate.output_generation_run_id is None
                    and not histories[candidate.id].is_repair_child(candidate.id)
                ),
                None,
            )
            selected = [run] if run is not None else []
        else:
            selected = index_runs
            if not include_repairs:
                selected = [
                    run for run in selected
                    if not histories[run.id].is_repair_child(run.id)
                ]
            if limit is not None and not narrow:
                # A full run can hold a large snapshot, so the limit is exact:
                # an assistant's answer has a size it may not exceed.
                selected = selected[:limit]
            elif limit is not None:
                by_id = {run.id: run for run in index_runs}

                def parent_of(run: _RunHistoryIndex) -> str | None:
                    output = run.output_generation_run_id
                    if output and output in by_id:
                        return output
                    history = histories[run.id]
                    if history.is_repair_child(run.id):
                        return history.root.id
                    return None

                def root_of(run: _RunHistoryIndex) -> str:
                    seen = {run.id}
                    while (parent := parent_of(by_id[run.id])) and parent not in seen:
                        seen.add(parent)
                        run = by_id[parent]
                    return run.id

                # A child, also a child's child, is listed with its root. A child whose
                # root is gone stands on its own.
                root_ids = {run.id: root_of(run) for run in index_runs}
                roots = [run.id for run in selected if root_ids[run.id] == run.id]
                chosen = set(roots[:limit])
                # Work on an old recording is shown while it goes on.
                chosen.update(
                    root_ids[run.id] for run in index_runs
                    if run.status in _WORKING
                )
                selected = [run for run in index_runs if root_ids[run.id] in chosen]
                if not include_repairs:
                    selected = [
                        run for run in selected
                        if not histories[run.id].is_repair_child(run.id)
                    ]
        if not selected:
            return None, []

        by_id = {run.id: run for run in index_runs}
        needed_ids = {run.id for run in selected}
        label_runs = list(selected)
        for selected_run in selected:
            output_run = by_id.get(selected_run.output_generation_run_id or "")
            if output_run is not None:
                needed_ids.add(output_run.id)
                label_runs.append(output_run)
        for label_run in label_runs:
            history = histories[label_run.id]
            needed_ids.add(history.root.id)
            needed_ids.update(child.id for child in history.repair_children)
            needed_ids.update(self._logical_run_ids(index_runs, history))
        hydrate_query = (
            select(GenerationRun)
            .where(
                GenerationRun.session_id == session_id,
                GenerationRun.id.in_(needed_ids),
            )
            .order_by(
                GenerationRun.sequence_number.desc(),
                GenerationRun.created_at.desc(),
            )
        )
        hydrated = (
            _select_narrow_runs(hydrate_query, session)
            if narrow
            else list(session.scalars(hydrate_query).all())
        )
        context = self._run_history_context(
            session, session_id, runs=hydrated, narrow=narrow
        )
        context["visible_sequences"] = self._visible_run_sequences(index_runs, histories)
        return context, [context["runs_by_id"][run.id] for run in selected]

    @staticmethod
    def _logical_run_ids(
        runs: Sequence[GenerationRun | _RunHistoryIndex],
        history: GenerationRunHistory,
    ) -> set[str]:
        logical_ids = {history.root.id}
        logical_ids.update(child.id for child in history.repair_children)
        plan_ids = {history.root.plan_revision_id, *(child.plan_revision_id for child in history.repair_children)}
        for run in runs:
            if run.output_generation_run_id in logical_ids and run.plan_revision_id in plan_ids:
                logical_ids.add(run.id)
        return logical_ids

    @staticmethod
    def _logical_usage_events(
        context: RepairHistoryContext,
        history: GenerationRunHistory,
    ) -> list[UsageEvent]:
        """Collect usage for a logical run, de-duplicating shared ownership."""

        logical_ids = GenerationHistoryReader._logical_run_ids(context["runs"], history)
        events: list[UsageEvent] = []
        # Costs are float sums, so a set's iteration order (which depends on
        # PYTHONHASHSEED) would make the reported total vary by a few ulps.
        for run_id in sorted(logical_ids):
            events.extend(context["usage_by_run_id"].get(run_id, ()))
        return events

    @staticmethod
    def _timing_repair_status(
        root: GenerationRun,
        history: GenerationRunHistory,
        root_job: Job | None,
        repair_job: Job | None = None,
    ) -> tuple[str, bool]:
        """Infer repair state while keeping optional repair failures local."""

        attempt_children = GenerationHistoryReader._repair_attempt_children(
            history, root_job, repair_job
        )
        governing_job = repair_job or root_job
        job_active = governing_job is not None and governing_job.status in {
            "queued", "running", "cancel_requested"
        }
        # A crashed/stopped job can leave a child queued or an outcome pending.
        # Such leftovers must not keep the logical run "repairing" forever.
        if root.status == "failed" or (
            governing_job is not None and governing_job.status == "failed"
        ):
            return "failed", False
        if root.status in {"canceled", "stopped", "paused"} or (
            governing_job is not None
            and governing_job.status in {"canceled", "interrupted"}
        ):
            return "stopped", False
        if repair_job is not None and job_active:
            # A post-run repair job owns its own active state even before it
            # stages the first child; progress may legitimately still be zero.
            return "running", True
        active_child = any(
            GenerationHistoryReader._run_history_active(child, None)
            for child in attempt_children
        )
        if (active_child and (governing_job is None or job_active)) or (
            governing_job is not None
            and job_active
            and (attempt_children or float(governing_job.progress or 0) >= 0.85)
        ):
            return "running", True

        outcomes = {
            str(
                history.repair_operations.get(str(child.id), {}).get(
                    "repair_status"
                )
                or ""
            )
            for child in attempt_children
        }
        if "failed" in outcomes or any(
            child.status == "failed" for child in attempt_children
        ):
            return "failed", False
        if "stopped" in outcomes or any(
            child.status in {"canceled", "stopped"} for child in attempt_children
        ):
            return "stopped", False
        if "pending" in outcomes or active_child:
            return "stopped", False
        return "completed", False

    def _timing_repair_payload(
        self,
        context: RepairHistoryContext,
        history: GenerationRunHistory,
        root: GenerationRun,
        root_job: Job | None,
        *,
        repair_job: Job | None = None,
        continuable: bool = False,
    ) -> tuple[dict[str, Any], bool]:
        status, active = self._timing_repair_status(
            root, history, root_job, repair_job
        )
        receipt_job = repair_job or root_job
        # A workflow continuation stores the generation stage's result inside
        # its own receipt, so read the counters where that job put them.
        receipt = pass_receipt(
            receipt_job.result_json if receipt_job is not None else None
        )
        # A post-run repair job owns its own evidence. The root job's receipt
        # belongs to the inline first-pass, so borrowing it while the repair
        # has not written anything would report someone else's progress.
        awaiting_receipt = repair_job is not None and not receipt
        attempt_children = GenerationHistoryReader._repair_attempt_children(
            history, root_job, repair_job
        )
        rejections = receipt.get("repair_rejection_reasons") or {}
        if not isinstance(rejections, dict):
            rejections = {}

        def _count(value: object) -> int:
            return value if type(value) is int and value >= 0 else 0

        checked = _count(receipt.get("repair_checked_blocks"))
        candidates = _count(receipt.get("repair_candidate_blocks"))
        attempt_statuses = [
            str(
                history.repair_operations.get(str(child.id), {}).get("repair_status")
                or ""
            )
            for child in attempt_children
        ]
        attempt_applied = sum(1 for value in attempt_statuses if value == "applied")
        rejected_attempts = sum(
            1
            for value in attempt_statuses
            if value in {"not_applied", "failed", "stopped"}
        )
        repaired = _count(receipt.get("repaired_blocks"))
        if "repaired_blocks" not in receipt:
            repaired = attempt_applied
        attempted = _count(receipt.get("repair_attempted_blocks"))
        if "repair_attempted_blocks" not in receipt:
            attempted = _legacy_attempted_blocks(
                history, attempt_children, repaired, rejected_attempts
            )
        pass_completed = receipt.get("repair_completed")
        inspection_failed = bool(receipt.get("repair_inspection_failed")) or (
            "timing_inspection_failed" in rejections
        )
        # Older receipts predate repair_completed. A recorded stop is decisive
        # evidence that the pass did not finish, even with checked blocks.
        stopped_without_completion = (
            pass_completed is not True and "generation_stopped" in rejections
        )
        regroup_outcome = _regroup_receipt_outcome(receipt)
        skip_reason = None
        if status == "completed" and not awaiting_receipt:
            if repair_job is None and receipt.get("early_repair_status") == "failed":
                status = "failed"
            elif regroup_outcome is not None:
                # Regroup receipts use group counters, not repair counters, so
                # the repair branches below must not reinterpret them.
                status = regroup_outcome.status
                skip_reason = regroup_outcome.reason
            elif not attempt_children and checked == 0 and rejections:
                # A fail-closed early return with no checked speech blocks is
                # not a successful timing check. Distinguish missing or
                # unrecognised semantic context from a completed pass.
                status = "skipped"
                skip_reason = str(next(iter(rejections)))
            elif (
                pass_completed is False
                or inspection_failed
                or stopped_without_completion
            ):
                # Some blocks were checked but the pass never reached the end.
                status = "partial"
            elif repaired > 0 and (attempted > repaired or rejections):
                status = "partial"
            elif checked > 0 and repaired == 0:
                if (
                    candidates > 0
                    or attempted > 0
                    or rejected_attempts > 0
                    or rejections
                ):
                    # At least one inspected block was a repair candidate, but
                    # none was applied. That is a rejected attempt, not proof
                    # that no split was needed.
                    status = "rejected"
                else:
                    # Every inspected block kept its original audio because
                    # none needed a split. The check itself completed.
                    status = "no_effect"
        reported_pass_completed = pass_completed
        if awaiting_receipt and active:
            # The repair is still running with nothing written yet: it has not
            # completed the pass, and no counter may claim it inspected blocks.
            reported_pass_completed = False
        if (
            not isinstance(reported_pass_completed, bool)
            and regroup_outcome is not None
        ):
            # Regroup has no repair_completed; its own flag is the equivalent
            # evidence, and False means the pass stopped before every group.
            reported_pass_completed = regroup_outcome.completed
        result = history.result
        versions = []
        for child in history.repair_children:
            operation = history.repair_operations.get(str(child.id), {})
            versions.append(
                {
                    "generation_run_id": child.id,
                    "plan_revision_id": child.plan_revision_id,
                    "sequence_number": child.sequence_number,
                    "status": child.status,
                    "repair_status": operation.get("repair_status") or "unknown",
                    "repair_reason": operation.get("repair_reason"),
                    # Persisted operation reason (early_timing_repair vs
                    # passage_regroup); additive and authoritative for kind.
                    "reason": operation.get("reason"),
                    "source_block_ordinal": operation.get("source_block_ordinal"),
                    "created_at": child.created_at.isoformat(),
                }
            )
        reasons = {
            str(history.repair_operations.get(str(child.id), {}).get("reason") or "")
            for child in history.repair_children
        }
        if repair_job is not None and not attempt_children:
            # An explicit timing repair with nothing staged yet: the request
            # names the pass, whatever the root run or an earlier regroup of
            # it chose. Once it stages children their reasons decide.
            kind = "repair"
        elif REGROUP_REASON in reasons and EARLY_REPAIR_REASON in reasons:
            kind = MIXED_REASON
        elif REGROUP_REASON in reasons:
            kind = "regroup"
        elif EARLY_REPAIR_REASON in reasons:
            kind = "repair"
        elif not versions:
            # Zero children (e.g. repair enabled but nothing staged yet):
            # fall back to the immutable root snapshot's second-pass
            # selection. With children present the persisted reasons above
            # stay authoritative; never infer the operation from counts.
            from pandrator.logic.dubbing.passage_regroup import (
                select_second_pass,
                selection_is_partial,
            )

            snapshot = (
                root.settings_snapshot_json
                if isinstance(getattr(root, "settings_snapshot_json", None), dict)
                else {}
            )
            second_pass = select_second_pass(
                snapshot,
                operation=str(getattr(root, "operation", "") or ""),
                has_selected_ids=selection_is_partial(snapshot, None),
                workflow_kind=str(context.get("workflow_kind") or ""),
            )
            kind = (
                "regroup"
                if second_pass == "regroup"
                else "repair"
                if second_pass == "repair"
                else "unknown"
            )
        else:
            kind = "unknown"
        usage_events = self._logical_usage_events(context, history)
        # The pass owns the usage of its staged children only. Everything the
        # logical run spent stays available as usage_total so neither figure
        # can be mistaken for the other.
        repair_events = [
            event
            for child in history.repair_children
            for event in context["usage_by_run_id"].get(child.id, ())
        ]
        effect = receipt.get("repair_effect")
        if not isinstance(effect, dict):
            effect = None
        from .usage import usage_summary

        summary = {
            "result_generation_run_id": result.id,
            "result_plan_revision_id": result.plan_revision_id,
            "result_sequence_number": result.sequence_number,
            "applied_count": len(history.applied_children),
            "attempt_count": len(history.repair_children),
            # An interrupted pass whose accepted child is still active can be
            # picked up; the interface offers that continuation instead of a
            # refused request, and stops offering it once a part is running.
            "continuable": continuable and not active,
            # Additive diagnostics: the current attempt's receipt is the
            # authoritative evidence for a truthful status. A repair that has
            # written no receipt has inspected nothing it can report, so its
            # counters stay unknown rather than borrowing the inline pass.
            "checked_count": None if awaiting_receipt else checked,
            "candidate_count": None if awaiting_receipt else candidates,
            "attempted_count": None if awaiting_receipt else attempted,
            "pass_completed": reported_pass_completed
            if isinstance(reported_pass_completed, bool)
            else None,
            "no_effect": status == "no_effect",
            "status": status,
            "kind": kind,
            "reason": skip_reason,
            "error_code": (
                str(getattr(receipt_job, "error_code", None))
                if getattr(receipt_job, "error_code", None)
                else None
            ),
            "error_message": (
                str(getattr(receipt_job, "error_message", None))
                if getattr(receipt_job, "error_message", None)
                else None
            ),
            "repair_rejection_reasons": rejections if isinstance(rejections, dict) else {},
            "versions": versions,
            # The second pass's own spending.
            "usage": usage_summary(repair_events),
            # The whole logical run, including first-pass synthesis.
            "usage_total": usage_summary(usage_events),
            "effect": effect,
        }
        return summary, active

    @overload
    def _run_payload(
        self,
        session: Session,
        run: None,
        *,
        _context: RunHistoryContext | None = None,
    ) -> None: ...

    @overload
    def _run_payload(
        self,
        session: Session,
        run: GenerationRun,
        *,
        _context: RunHistoryContext | None = None,
        _usage_cache: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]: ...

    def _run_payload(
        self,
        session: Session,
        run: GenerationRun | None,
        *,
        _context: RunHistoryContext | None = None,
        _usage_cache: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        if run is None:
            return None
        if _context is not None:
            context = _context
        else:
            # One run's payload reads only the runs it needs. The narrow loader
            # is not used: those rows are hydrated in full, exactly as the
            # whole-history context loads them.
            context, _ = self._selected_run_context(
                session, run.session_id, run_ids=[run.id]
            )
            if context is None:
                # The run is not in this session's index; read the history as
                # before rather than inventing a context for it.
                context = self._run_history_context(session, run.session_id)
        history = context["histories"].get(run.id)
        if history is None:
            history = GenerationRunHistory(
                root=run,
                repair_children=(),
                result=run,
                repair_operations={},
            )
        job = context["jobs_by_id"].get(run.job_id) if run.job_id else None
        output_run = (
            context["runs_by_id"].get(run.output_generation_run_id)
            if run.output_generation_run_id
            else run
        )
        output_run_id = output_run.id if output_run is not None else run.id
        label_run = output_run or run
        visible_sequence = context["visible_sequences"].get(
            label_run.id, label_run.sequence_number
        )
        repair_number = None
        parent_label = None
        label_history = context["histories"].get(label_run.id, history)
        if label_history.is_repair_child(label_run.id):
            repair_number = next(
                index
                for index, child in enumerate(label_history.repair_children, start=1)
                if child.id == label_run.id
            )
            root_sequence = context["visible_sequences"].get(
                label_history.root.id, label_history.root.sequence_number
            )
            parent_label = self._run_label(
                label_history.root,
                display_sequence=root_sequence,
            )
        assembly = context["assemblies_by_run_id"].get(output_run_id)
        take_count = context["take_counts"].get(output_run_id, 0)
        from .usage import usage_summary

        usage = context["usage_by_run_id"].get(output_run_id, [])
        if _usage_cache is not None and output_run_id in _usage_cache:
            usage_value = _usage_cache[output_run_id]
        else:
            usage_value = usage_summary(usage)
            if _usage_cache is not None:
                _usage_cache[output_run_id] = usage_value
        snapshot = dict(run.settings_snapshot_json or {})
        modal_snapshot = {
            key: deepcopy(snapshot[key])
            for key in ("tts", "rvc", "selected_segment_override")
            if isinstance(snapshot.get(key), dict)
        }
        from .generation_failure_reads import run_failure_fields

        failure_fields = run_failure_fields(
            session,
            (job.result_json or {}).get("failed_segments")
            if job is not None and isinstance(job.result_json, dict)
            else None,
            plan_revision_id=run.plan_revision_id,
            run_status=run.status,
            job_error_message=job.error_message if job is not None else None,
        )
        payload = {
            "id": run.id,
            "session_id": run.session_id,
            "plan_revision_id": run.plan_revision_id,
            "source_generation_run_id": run.source_generation_run_id,
            "output_generation_run_id": run.output_generation_run_id,
            "sequence_number": run.sequence_number,
            "operation": run.operation,
            "label": self._run_label(
                label_run,
                display_sequence=visible_sequence,
                parent_label=parent_label,
                repair_number=repair_number,
            ),
            "job_id": run.job_id,
            "status": run.status,
            "progress": 1.0
            if run.status == "completed"
            else float(job.progress)
            if job
            else 0.0,
            "pause_requested": run.pause_requested,
            "cancel_requested": run.cancel_requested,
            "resume_source_on_completion": run.resume_source_on_completion,
            "settings_hash": run.settings_hash,
            # A run has a full reproducibility snapshot, but the history UI
            # needs only speech settings to seed an alternate take.  Do not
            # turn this list endpoint into a settings-data side channel.
            "settings_snapshot": modal_snapshot,
            **failure_fields,
            "take_count": take_count,
            "usage": usage_value,
            "progress_detail": job.progress_detail if job else None,
            "assembly": (
                self._assembly_payload(
                    assembly,
                    context["jobs_by_id"].get(assembly.job_id) if assembly.job_id else None,
                )
                if assembly
                else None
            ),
            "created_at": run.created_at.isoformat(),
            "updated_at": run.updated_at.isoformat(),
        }
        from .generation_audio_versions import audio_version_summary

        version = audio_version_summary(run)
        if version is not None:
            payload["audio_version"] = version
            payload["audio_version_assemblies"] = {
                side: {key: value for key, value in self._assembly_payload(
                    record, context["jobs_by_id"].get(record.job_id) if record.job_id else None
                ).items() if key != "settings"}
                for side, record in context["assembly_versions_by_run_id"].get(run.id, {}).items()
            }
            if payload["assembly"]:
                payload["assembly"] = {key: value for key, value in payload["assembly"].items() if key != "settings"}
            names = ", ".join(item["label"] for item in version["selectors"])
            service = str((snapshot.get("tts") or {}).get("model") or (snapshot.get("tts") or {}).get("service") or "")
            count = version["target_count"]
            unit = "segment" if count == 1 else "segments"
            payload["label"] = f"Recast {names} · {count} {unit}" + (f" · {service}" if service else "")
            payload["take_count"] = version["generated_count"]

        # A stale recording may be waiting for its replacement, rather than
        # being stuck in synthesis. Expose queue state without changing takes.
        payload["queued_segment_ids"] = (
            list((job.payload_json or {}).get("segment_ids") or [])
            if job is not None and job.status == "queued" else []
        )
        payload["waiting_for_job"] = None
        if job is not None and job.status == "queued":
            blocker = next(
                (candidate for candidate in context["blocking_jobs"] if candidate.id != job.id),
                None,
            )
            if blocker is not None:
                payload["waiting_for_job"] = {
                    "id": blocker.id,
                    "kind": blocker.kind,
                    "progress_detail": blocker.progress_detail,
                }

        is_original_root = (
            run.output_generation_run_id is None and history.root.id == run.id
        )
        timing_repair = None
        repair_active = False
        repair_jobs = context["repair_jobs_by_root"].get(run.id, ())
        repair_job = max(
            repair_jobs,
            key=lambda item: (item.created_at, item.id),
            default=None,
        )
        if GenerationHistoryReader._repair_job_is_stale(run, job, repair_job):
            # A pause followed by a resume starts a newer generation attempt.
            # The canceled repair belongs to the superseded attempt and must
            # not keep this logical run reporting a stopped secondary pass.
            repair_job = None
        from pandrator.logic.dubbing.passage_regroup import (
            COMPLETES_RUN_KEY,
            second_pass_skip,
            select_second_pass,
            selection_is_partial,
        )

        if repair_job is not None:
            # A durable post-run repair request is authoritative even when
            # the original synthesis job did not run a second pass itself.
            second_pass = "repair"
        else:
            second_pass = None if version is not None else select_second_pass(
                snapshot,
                operation=str(run.operation or ""),
                has_selected_ids=selection_is_partial(snapshot, None),
                workflow_kind=str(context["workflow_kind"] or ""),
            )
        # A historical completed run predating a repair-policy change must
        # not retrospectively claim that a newly eligible pass actually ran.
        # A post-pass writes a durable result key even when it found no
        # repairable blocks. Repair children are also authoritative. Failed
        # or canceled jobs cannot be shown as perpetually "repair pending"
        # after an optional pass crashes without writing that receipt.
        if (
            repair_job is None
            and job is not None
            and job.status in {"succeeded", "failed", "canceled"}
        ):
            # Read the receipt where the job put it: top level for a plain
            # generation job, a stage entry for a workflow continuation.
            receipt = pass_receipt(job.result_json)
            # A pass that failed before it counted anything leaves its status.
            if (
                second_pass == "repair"
                and not history.repair_children
                and "repaired_blocks" not in receipt
                and receipt.get("early_repair_status") != "failed"
            ):
                second_pass = None
            elif (
                second_pass == "regroup"
                and not history.repair_children
                and "regrouped_groups" not in receipt
                and receipt.get("regroup_status") != "failed"
            ):
                second_pass = None
        repair_enabled = second_pass == "repair" and run.operation in {
            "generate",
            "resume",
        }
        # A regroup pass writes its receipt on the source generation job even
        # when it merged nothing (skip, no eligible groups, interruption). A
        # terminal receipt is proof the pass ran, so expose its outcome instead
        # of silently omitting history. Only terminal jobs qualify: an active
        # generation has not started its second pass yet.
        regroup_receipt = bool(
            is_original_root
            and second_pass == "regroup"
            and not history.repair_children
            and repair_job is None
            and job is not None
            and job.status in {"succeeded", "failed", "canceled"}
        )
        if (
            is_original_root
            and (history.repair_children or repair_enabled or regroup_receipt)
        ):
            timing_repair, repair_active = self._timing_repair_payload(
                context,
                history,
                run,
                job,
                repair_job=repair_job,
                # Offered only where admission would accept it.
                continuable=continuation_refusal(session, run) is None
                and interrupted_repair_pass(session, run.id) is not None,
            )
            payload["timing_repair"] = timing_repair
            if repair_active:
                payload["status"] = "running"
                payload["phase"] = "repairing_timing"
                active_job = repair_job or job
                if active_job is not None and active_job.status in {
                    "queued",
                    "running",
                    "cancel_requested",
                }:
                    payload["progress"] = float(active_job.progress)

        payload["early_repair_parent_run_id"] = (
            history.root.id if history.is_repair_child(run.id) else None
        )
        # Which optional second pass this run's mode selects (repair for
        # legacy planning, regroup for passage-first planning, else None).
        payload["second_pass"] = second_pass
        # Why the pass this run's settings ask for does not run. A repair the
        # user started afterwards answers for itself in ``timing_repair``.
        skipped = (
            second_pass_skip(
                snapshot,
                operation=str(run.operation or ""),
                has_selected_ids=selection_is_partial(snapshot, None),
                workflow_kind=str(context["workflow_kind"] or ""),
            )
            if is_original_root and version is None and timing_repair is None
            else None
        )
        payload["second_pass_skipped"], payload["second_pass_skip_reason"] = (
            skipped or (None, None)
        )
        # The interrupted run whose missing passages this one voiced.
        payload["completes_generation_run_id"] = snapshot.get(COMPLETES_RUN_KEY)
        payload["result_generation_run_id"] = (
            history.result.id if is_original_root else run.id
        )
        return payload

    def repair_result(self, session: Session, run: GenerationRun) -> str:
        """The run whose audio includes every accepted repair of ``run``.

        A repair that was not accepted has none: its audio stands for itself.
        """

        runs, revisions = self._history_index(session, run.session_id)
        history = build_generation_run_history(runs, revisions).get(run.id)
        if history is None or (
            history.is_repair_child(run.id)
            and run.id not in {child.id for child in history.applied_children}
        ):
            return run.id
        return str(history.result.id)

    def repair_outcome(
        self, session: Session, session_id: str, run_id: str
    ) -> dict[str, Any] | None:
        """What became of a finished run's optional second pass, in short.

        None when the run's settings ask for none. It narrows the runs it
        reads, so ``session`` must hold none loaded whole.
        """

        from pandrator.logic.dubbing.passage_regroup import second_pass_skip_text

        context, runs = self._selected_run_context(
            session, session_id, run_ids=[run_id], narrow=True
        )
        if context is None:
            return None
        payload = self._run_payload(session, runs[0], _context=context)
        repair = payload.get("timing_repair")
        if isinstance(repair, dict):
            effect = repair["effect"] or {}
            return {
                "status": repair["status"],
                "kind": repair["kind"],
                "applied_count": repair["applied_count"],
                "attempt_count": repair["attempt_count"],
                "reason": repair["reason"],
                "detail": None,
                # Unknown unless the pass placed every block.
                "remaining_late_cues": effect.get("remaining_late_cues"),
                "remaining_worst_lag_ms": effect.get("remaining_worst_lag_ms"),
            }
        reason = payload["second_pass_skip_reason"]
        if reason is None:
            return None
        return {
            "status": "skipped",
            "kind": payload["second_pass_skipped"],
            "applied_count": 0,
            "attempt_count": 0,
            "reason": reason,
            "detail": second_pass_skip_text(payload["second_pass_skipped"], reason),
            "remaining_late_cues": None,
            "remaining_worst_lag_ms": None,
        }

    def list_runs(
        self,
        session_id: str,
        *,
        include_repairs: bool = True,
        limit: int | None = None,
        view: str = "full",
    ) -> list[dict[str, Any]]:
        """List runs; ``view="compact"`` loads only what the compact projection reads.

        Compact payloads carry narrowed snapshots and assembly settings, so
        only project them with ``project_generation_run(..., "compact")``.
        In the compact view the limit counts whole voiceovers, and the runs that
        recorded a part of one again or repaired it come with it; in the full
        view it counts runs.
        The narrowing never changes stored rows, in either branch.
        """
        if view not in ("full", "compact"):
            raise ValueError(f"Unknown run list view: {view!r}")
        narrow = view == "compact"
        if limit is not None:
            with self.database.snapshot_session() as session:
                require_current_session_access(session, session_id)
                context, runs = self._selected_run_context(
                    session, session_id, include_repairs=include_repairs, limit=limit,
                    narrow=narrow,
                )
                if context is None:
                    return []
                usage_cache: dict[str, dict[str, Any]] = {}
                return [
                    self._run_payload(session, run, _context=context, _usage_cache=usage_cache)
                    for run in runs
                ]
        with self.database.session() as session:
            require_current_session_access(session, session_id)
            context = self._run_history_context(session, session_id, narrow=narrow)
            runs = context["runs"]
            if not include_repairs:
                runs = [
                    run for run in runs
                    if not context["histories"][run.id].is_repair_child(run.id)
                ]
            usage_cache = {}
            return [
                self._run_payload(session, run, _context=context, _usage_cache=usage_cache)
                for run in runs
            ]

    def latest_run(self, session_id: str) -> dict[str, Any] | None:
        with self.database.snapshot_session() as session:
            require_current_session_access(session, session_id)
            context, runs = self._selected_run_context(session, session_id, latest=True)
            if context is None:
                return None
            return self._run_payload(session, runs[0], _context=context)

    @staticmethod
    def _assembly_payload(
        record: OutputAssembly,
        job: Job | None = None,
    ) -> dict[str, Any]:
        return {
            "id": record.id,
            "session_id": record.session_id,
            "generation_run_id": record.generation_run_id,
            "audio_version_side": (record.settings_json or {}).get("audio_version_side"),
            "job_id": record.job_id,
            "artifact_id": record.artifact_id,
            "status": record.status,
            "progress": (
                1.0
                if record.status in {"completed", "stale"}
                else float(job.progress)
                if job
                else 0.0
            ),
            "progress_detail": job.progress_detail if job else None,
            "settings_hash": record.settings_hash,
            "error_message": record.error_message,
            "settings": deepcopy(record.settings_json or {}),
            "created_at": record.created_at.isoformat(),
            "updated_at": record.updated_at.isoformat(),
        }
