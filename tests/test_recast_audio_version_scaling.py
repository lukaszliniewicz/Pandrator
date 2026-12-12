"""Regression and scaling tests for Story 8.3 recast audio versions (R8–R10).

Verifies:
- R8: Chunked batch validation, clone/manifest insertion, and batched undo preview
  with bounded SQL statement counts (O(ceil(N / 500))) and zero per-row flushes.
- R9: Constant-work per-take recording on v2 normalized recast runs (constant SQL
  count, zero UPDATE generation_runs, constant written bytes, compact header),
  plus end-to-end assembly, coverage, comparison export, undo, and CASCADE delete.
- R10: Full backward compatibility for legacy v1 audio_version_json runs, including
  bit-for-bit v1 selection_hash parity and every undo safety check.
- Migration 0097: Upgrade, idempotency, zero unindexed FKs, structural mismatch
  rejection, lossless v2->v1 downgrade, and clean re-upgrade.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import threading
import wave
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import event, select, text

from pandrator.runtime import DataPaths
from pandrator.web import plan_blocks
from pandrator.web.artifacts import sha256_file
from pandrator.web.comparison_exports import (
    prepare_comparison_export,
    revalidate_comparison_export_in_session,
)
from pandrator.web.database import SCHEMA_HEAD, Database, sqlite_url, upgrade_database
from pandrator.web.generation_audio_version_assembly import audio_version_assembly_selection
from pandrator.web.generation_audio_versions import (
    audio_version_applied_take_ids,
    audio_version_generated_take_ids,
    audio_version_summary,
    audio_version_take_ids,
    audio_version_target_segment_ids,
    audio_version_undo_updates,
    ensure_recast_audio_version,
    initialize_audio_version,
    is_recast_audio_version,
    mark_audio_version_undone,
    preview_audio_version_undo,
    record_audio_version_take,
)
from pandrator.web.generation_operations import get_generation_run_coverage
from pandrator.web.job_identity import job_creation_ownership
from pandrator.web.jobs import JobQueue
from pandrator.web.models import (
    Artifact,
    AudioTake,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    GenerationSegment,
    Job,
    SessionRecord,
    generation_audio_version_segments_table,
    new_id,
)
from pandrator.web.projects.artifact_identity import resolve_artifact_ownership
from pandrator.web.projects.identity import create_session_project
from pandrator.web.settings_policy import RevisionConflict, stable_hash
from pandrator.web.workflow_generation_finalization import finalize_generation_run
from pandrator.web.workspace import GenerationService, WorkspaceSettingsService
from tests.test_generation_recast import case as case
from tests.test_generation_recast import recast_case as recast_case

MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "pandrator" / "web" / "migrations"
MIGRATION_0097_PATH = MIGRATIONS_DIR / "versions" / "0097_recast_audio_version_segments.py"


def _alembic_config(db_path: Path) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", sqlite_url(db_path))
    return cfg


def _load_migration_0097() -> Any:
    spec = importlib.util.spec_from_file_location("migration_0097_test", MIGRATION_0097_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_wav(path: Path, *, frames: int = 800) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(b"\x00\x00" * frames)


def _param_bytes(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, bytes):
        return len(value)
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    if isinstance(value, dict):
        return sum(_param_bytes(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return sum(_param_bytes(v) for v in value)
    return len(str(value).encode("utf-8"))


class _SqlRecorder:
    def __init__(self, engine: Any) -> None:
        self._engine = engine
        self.statements: list[str] = []
        self.write_param_bytes: int = 0
        self.generation_run_updates: int = 0

    def _before(
        self,
        _conn: Any,
        _cursor: Any,
        statement: str,
        parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        normalized = " ".join(statement.split())
        self.statements.append(normalized)
        lowered = normalized.lower()
        if lowered.startswith(("insert", "update")):
            self.write_param_bytes += _param_bytes(parameters)
        if lowered.startswith("update generation_runs "):
            self.generation_run_updates += 1

    def __enter__(self) -> _SqlRecorder:
        event.listen(self._engine, "before_cursor_execute", self._before)
        return self

    def __exit__(self, *_exc: Any) -> None:
        event.remove(self._engine, "before_cursor_execute", self._before)


def _unindexed_foreign_keys(db_path: Path) -> list[tuple[str, list[str], str]]:
    """Mirror Story 8.1 R2 check: every FK column prefix must be covered by an index."""
    unindexed: list[tuple[str, list[str], str]] = []
    with closing(sqlite3.connect(db_path)) as conn:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        for table in tables:
            quoted = table.replace('"', '""')
            fk_groups: dict[int, list[tuple[int, str, str]]] = {}
            for row in conn.execute(f'PRAGMA foreign_key_list("{quoted}")').fetchall():
                fk_id, seq, ref_table, from_col = int(row[0]), int(row[1]), str(row[2]), str(row[3])
                fk_groups.setdefault(fk_id, []).append((seq, from_col, ref_table))
            if not fk_groups:
                continue
            index_prefixes: list[list[str]] = []
            for idx_row in conn.execute(f'PRAGMA index_list("{quoted}")').fetchall():
                idx_name = str(idx_row[1]).replace('"', '""')
                cols = [
                    str(col[2])
                    for col in conn.execute(f'PRAGMA index_info("{idx_name}")').fetchall()
                    if col[2] is not None
                ]
                if cols:
                    index_prefixes.append(cols)
            # Also handle integer/explicit PKs when SQLite doesn't synthesize an autoindex.
            pk_cols = [
                (int(row[5]), str(row[1]))
                for row in conn.execute(f'PRAGMA table_info("{quoted}")').fetchall()
                if int(row[5]) > 0
            ]
            if pk_cols:
                index_prefixes.append([name for _, name in sorted(pk_cols)])
            for items in fk_groups.values():
                items.sort()
                fk_cols = [col for _, col, _ in items]
                ref_table = items[0][2]
                if not any(prefix[: len(fk_cols)] == fk_cols for prefix in index_prefixes):
                    unindexed.append((table, fk_cols, ref_table))
    return unindexed


def _seed_recast_fixture(
    tmp_path: Path,
    *,
    segment_count: int,
    missing_baseline_indices: set[int] | None = None,
    stale_baseline_indices: set[int] | None = None,
    write_wav_files: bool = False,
) -> dict[str, Any]:
    paths = DataPaths.from_value(tmp_path / "data").ensure()
    upgrade_database(paths.database)
    database = Database(paths.database)
    missing_set = missing_baseline_indices or set()
    stale_set = stale_baseline_indices or set()
    with database.immediate_session() as session:
        record = SessionRecord(name="Recast scaling fixture")
        create_session_project(session, record)
        plan = GenerationPlan(session_id=record.id)
        session.add(plan)
        session.flush()
        revision = GenerationPlanRevision(
            plan_id=plan.id, revision_number=1, content_hash="plan-hash"
        )
        session.add(revision)
        session.flush()
        plan.active_revision_id = revision.id
        root = GenerationRun(
            session_id=record.id,
            plan_revision_id=revision.id,
            sequence_number=1,
            operation="generate",
            status="completed",
            settings_snapshot_json={"tts": {"service": "openai_tts", "model": "tts-1"}},
        )
        job_ownership = job_creation_ownership(session, session_id=record.id)
        job = Job(
            workspace_id=job_ownership.workspace_id,
            project_id=job_ownership.project_id,
            kind="generation.run",
            session_id=record.id,
            status="running",
        )
        session.add_all([root, job])
        session.flush()
        run = GenerationRun(
            session_id=record.id,
            plan_revision_id=revision.id,
            sequence_number=2,
            operation="regenerate",
            status="running",
            job_id=job.id,
            source_generation_run_id=root.id,
            settings_snapshot_json={
                "tts": {"service": "openai_tts", "model": "tts-1", "voice": "nova"},
                "audio": {"sentence_silence_ms": 250},
                "large_padding": "x" * 16_384,
            },
        )
        session.add(run)
        segments = [
            GenerationSegment(
                plan_id=plan.id,
                plan_revision_id=revision.id,
                ordinal=idx,
                text=f"Segment {idx} text.",
                voice="Original voice",
                speaker="Narrator",
                status="completed" if idx not in missing_set else "ready",
            )
            for idx in range(segment_count)
        ]
        session.add_all(segments)
        session.flush()

        art_owner = resolve_artifact_ownership(session, session_id=record.id)
        artifacts: list[Artifact] = []
        takes: list[AudioTake] = []
        baseline_map: dict[str, str] = {}
        for idx, _segment in enumerate(segments):
            if idx in missing_set:
                continue
            rel = f"sessions/{record.id}/audio/base-{idx}.wav"
            content_hash = f"base-hash-{idx}"
            size_bytes = 1644
            if write_wav_files:
                wav_path = paths.managed_path(rel)
                _write_wav(wav_path)
                content_hash = sha256_file(wav_path)
                size_bytes = wav_path.stat().st_size
            art = Artifact(
                workspace_id=art_owner.workspace_id,
                project_id=art_owner.project_id,
                session_id=record.id,
                kind="audio",
                role="generation_take",
                relative_path=rel,
                mime_type="audio/wav",
                size_bytes=size_bytes,
                content_hash=content_hash,
                state="current",
            )
            artifacts.append(art)
        session.add_all(artifacts)
        session.flush()

        art_iter = iter(artifacts)
        for idx, segment in enumerate(segments):
            if idx in missing_set:
                continue
            art = next(art_iter)
            take = AudioTake(
                generation_segment_id=segment.id,
                generation_run_id=root.id,
                artifact_id=art.id,
                status="stale" if idx in stale_set else "completed",
                is_active=True,
                kind="tts",
                settings_hash="orig-hash",
                duration_ms=1000,
            )
            takes.append(take)
        session.add_all(takes)
        session.flush()
        for take in takes:
            baseline_map[take.generation_segment_id] = take.id

        return {
            "paths": paths,
            "database": database,
            "session_id": record.id,
            "plan_id": plan.id,
            "revision_id": revision.id,
            "root_id": root.id,
            "run_id": run.id,
            "job_id": job.id,
            "segment_ids": [seg.id for seg in segments],
            "baseline_take_ids": baseline_map,
        }


def _create_take(
    session: Any,
    env: dict[str, Any],
    segment_id: str,
    *,
    run_id: str | None = None,
    applied: bool = True,
    status: str = "completed",
    artifact_state: str = "current",
    write_wav_files: bool = False,
    suffix: str = "",
) -> AudioTake:
    art_owner = resolve_artifact_ownership(session, session_id=env["session_id"])
    rel = f"sessions/{env['session_id']}/audio/gen-{segment_id}{suffix}.wav"
    content_hash = f"gen-hash-{segment_id}{suffix}"
    size_bytes = 1644
    if write_wav_files:
        wav_path = env["paths"].managed_path(rel)
        _write_wav(wav_path)
        content_hash = sha256_file(wav_path)
        size_bytes = wav_path.stat().st_size
    art = Artifact(
        workspace_id=art_owner.workspace_id,
        project_id=art_owner.project_id,
        session_id=env["session_id"],
        kind="audio",
        role="generation_take",
        relative_path=rel,
        mime_type="audio/wav",
        size_bytes=size_bytes,
        content_hash=content_hash,
        state=artifact_state,
    )
    session.add(art)
    session.flush()
    if applied:
        for old in session.scalars(
            select(AudioTake).where(
                AudioTake.generation_segment_id == segment_id,
                AudioTake.is_active.is_(True),
            )
        ):
            old.is_active = False
            old.revision += 1
    take = AudioTake(
        generation_segment_id=segment_id,
        generation_run_id=run_id if run_id is not None else env["run_id"],
        artifact_id=art.id,
        status=status,
        is_active=applied,
        kind="tts",
        settings_hash="recast-hash",
        duration_ms=1100,
    )
    session.add(take)
    session.flush()
    return take


# ---------------------------------------------------------------------------
# R8: Batched initialize_audio_version (multi-hundred segments + validation)
# ---------------------------------------------------------------------------


def test_r8_batched_initialize_audio_version_crosses_chunk_boundary_and_handles_pending_state(
    tmp_path: Path,
) -> None:
    # 549 persisted + 1 unflushed = 550 segments (> 500 chunk boundary).
    missing_indices = set(range(10, 40))  # 30 targets with no baseline
    stale_indices = {0, 1, 50, 51, 500}
    env = _seed_recast_fixture(
        tmp_path,
        segment_count=549,
        missing_baseline_indices=missing_indices,
        stale_baseline_indices=stale_indices,
    )
    try:
        with env["database"].immediate_session() as session:
            # Resolve ownership and existing rows first so zero autoflushes run
            # between adding the new ORM objects and calling initialize_audio_version().
            art_owner = resolve_artifact_ownership(session, session_id=env["session_id"])
            run = session.get(GenerationRun, env["run_id"])
            assert run is not None
            dirty_seg_id = env["segment_ids"][1]
            dirty_take = session.get(AudioTake, env["baseline_take_ids"][dirty_seg_id])
            assert dirty_take is not None

            # Pre-assign IDs and leave a new target segment, a new baseline artifact
            # + take (for an existing segment with no prior baseline), and a dirty
            # take update genuinely unflushed so initialize_audio_version()'s upfront
            # flush persists all pending inserts/updates before batch validation.
            pending_seg_id = new_id()
            pending_take_seg_id = env["segment_ids"][10]
            pending_art_id = new_id()
            pending_take_id = new_id()
            pending_seg = GenerationSegment(
                id=pending_seg_id,
                plan_id=env["plan_id"],
                plan_revision_id=env["revision_id"],
                ordinal=549,
                text="Pending unflushed segment.",
                status="ready",
            )
            pending_art = Artifact(
                id=pending_art_id,
                workspace_id=art_owner.workspace_id,
                project_id=art_owner.project_id,
                session_id=env["session_id"],
                kind="audio",
                role="generation_take",
                relative_path=f"sessions/{env['session_id']}/audio/pending.wav",
                state="current",
            )
            pending_take = AudioTake(
                id=pending_take_id,
                generation_segment_id=pending_take_seg_id,
                generation_run_id=env["root_id"],
                artifact_id=pending_art_id,
                status="completed",
                is_active=True,
                kind="tts",
                duration_ms=1234,
            )
            dirty_take.duration_ms = 2345
            session.add_all([pending_seg, pending_art, pending_take])

            assert pending_seg in session.new
            assert pending_art in session.new
            assert pending_take in session.new
            assert dirty_take in session.dirty

            all_seg_ids = [*env["segment_ids"], pending_seg_id]
            # 50 non-target segments keep baseline takes; 500 are targets (in custom order).
            targets = list(reversed(all_seg_ids[50:]))
            baseline_map = {**env["baseline_take_ids"], pending_take_seg_id: pending_take_id}

            with _SqlRecorder(env["database"].engine) as rec:
                initialize_audio_version(
                    session,
                    run,
                    baseline_map,
                    targets,
                    [{"key": "speaker:narrator", "label": "Narrator"}],
                )
                session.flush()

            # 550 segments -> upfront flush of pending objects + 2 chunks of 500 for
            # reads & inserts (<= 25 SQL statements total vs ~2,750+ before).
            assert len(rec.statements) <= 25, f"Too many SQL statements: {len(rec.statements)}"
            assert rec.generation_run_updates == 1

            # Compact v2 header + has_audio_version flag.
            assert run.has_audio_version is True
            assert run.audio_version_json is not None
            assert run.audio_version_json["version"] == 2
            assert run.audio_version_json["kind"] == "recast"
            assert run.audio_version_json["undone"] is False
            assert len(json.dumps(run.audio_version_json)) < 512

            # Verify exact target order, baseline clones, stale preservation, and summary.
            assert audio_version_target_segment_ids(run) == targets
            before = audio_version_take_ids(run, "before")
            after = audio_version_take_ids(run, "after")
            assert before == after
            assert before is not None and len(before) == len(baseline_map) == 520
            assert pending_seg_id not in before
            for idx in missing_indices - {10}:
                assert all_seg_ids[idx] not in before

            stale_clone = session.get(AudioTake, before[all_seg_ids[0]])
            assert stale_clone is not None
            assert stale_clone.status == "stale"
            assert stale_clone.is_active is False
            assert stale_clone.parent_take_id == baseline_map[all_seg_ids[0]]
            assert stale_clone.generation_run_id == run.id

            pending_clone = session.get(AudioTake, before[pending_take_seg_id])
            assert pending_clone is not None
            assert pending_clone.duration_ms == 1234
            assert pending_clone.parent_take_id == pending_take_id

            dirty_clone = session.get(AudioTake, before[dirty_seg_id])
            assert dirty_clone is not None
            assert dirty_clone.duration_ms == 2345
            assert dirty_clone.parent_take_id == dirty_take.id

            summary = audio_version_summary(run)
            assert summary == {
                "kind": "recast",
                "selectors": [{"key": "speaker:narrator", "label": "Narrator"}],
                "target_count": 500,
                "generated_count": 0,
                "applied_count": 0,
                "remaining_count": 500,
                "undone": False,
                "before_available": True,
            }
    finally:
        env["database"].dispose()


def test_r8_initialize_audio_version_error_messages_and_no_partial_corruption(
    tmp_path: Path,
) -> None:
    env = _seed_recast_fixture(tmp_path, segment_count=4)
    try:
        with env["database"].immediate_session() as session:
            run = session.get(GenerationRun, env["run_id"])
            assert run is not None
            s0, s1, s2, s3 = env["segment_ids"]
            bmap = env["baseline_take_ids"]

            # 1. Duplicate targets.
            with pytest.raises(ValueError, match="Recast target segments must be unique."):
                initialize_audio_version(session, run, bmap, [s0, s0], [])

            # 2. Non-standalone run.
            run.output_generation_run_id = env["root_id"]
            with pytest.raises(
                ValueError, match="Audio versions require a new standalone generation run."
            ):
                initialize_audio_version(session, run, bmap, [s0], [])
            run.output_generation_run_id = None

            # 3. Foreign / missing target.
            with pytest.raises(
                ValueError, match="Every recast target must belong to this speech plan."
            ):
                initialize_audio_version(session, run, bmap, [s0, "missing-seg"], [])

            # 4. Removed target.
            seg2 = plan_blocks.block_in_revision(session, env["revision_id"], s2)
            assert seg2 is not None
            seg2.removed = True
            session.flush()
            with pytest.raises(
                ValueError, match="Every recast target must belong to this speech plan."
            ):
                initialize_audio_version(session, run, {s0: bmap[s0]}, [s2], [])

            # 5. Baseline pointing at removed segment.
            with pytest.raises(
                ValueError,
                match="The selected baseline take is no longer available on this speech plan.",
            ):
                initialize_audio_version(session, run, {s2: bmap[s2]}, [s0], [])

            # 6. Baseline take belonging to another segment.
            with pytest.raises(
                ValueError,
                match="The selected baseline take is no longer available on this speech plan.",
            ):
                initialize_audio_version(session, run, {s0: bmap[s1]}, [s0], [])

            # 7. Baseline take with deleted artifact.
            t3 = session.get(AudioTake, bmap[s3])
            assert t3 is not None and t3.artifact_id is not None
            art3 = session.get(Artifact, t3.artifact_id)
            assert art3 is not None
            art3.state = "deleted"
            session.flush()
            with pytest.raises(
                ValueError,
                match="The selected baseline take is no longer available on this speech plan.",
            ):
                initialize_audio_version(session, run, {s3: bmap[s3]}, [s0], [])

            # Confirm zero partial rows or clones leaked on errors.
            assert run.audio_version_json is None
            assert run.has_audio_version is False
            assert (
                session.scalars(
                    select(generation_audio_version_segments_table.c.segment_id).where(
                        generation_audio_version_segments_table.c.run_id == run.id
                    )
                ).all()
                == []
            )
            assert (
                session.scalars(
                    select(AudioTake.id).where(AudioTake.generation_run_id == run.id)
                ).all()
                == []
            )

            # Valid initialization succeeds, then a second call is rejected.
            initialize_audio_version(session, run, {s0: bmap[s0]}, [s0], [])
            with pytest.raises(
                ValueError, match="Audio versions require a new standalone generation run."
            ):
                initialize_audio_version(session, run, {s0: bmap[s0]}, [s0], [])
    finally:
        env["database"].dispose()


# ---------------------------------------------------------------------------
# R9: Constant-work record_audio_version_take + applied=False preservation
# ---------------------------------------------------------------------------


def test_r9_constant_work_record_audio_version_take_and_error_guards(tmp_path: Path) -> None:
    env = _seed_recast_fixture(tmp_path, segment_count=260)
    try:
        # 240 targets + 20 non-targets.
        non_targets = env["segment_ids"][:20]
        targets = env["segment_ids"][20:]
        with env["database"].immediate_session() as session:
            run = session.get(GenerationRun, env["run_id"])
            assert run is not None
            initialize_audio_version(
                session,
                run,
                env["baseline_take_ids"],
                targets,
                [{"key": "speaker:narrator", "label": "Narrator"}],
            )
            header_after_init = json.dumps(run.audio_version_json, sort_keys=True)

        # Pre-create 220 takes outside the measured loop.
        take_specs: list[tuple[str, str, bool]] = []
        with env["database"].immediate_session() as session:
            for idx, seg_id in enumerate(targets[:220]):
                applied = (idx % 5) != 0
                take = _create_take(session, env, seg_id, applied=applied, suffix=f"-{idx}")
                take_specs.append((seg_id, take.id, applied))

        per_take_sql: list[int] = []
        per_take_bytes: list[int] = []
        total_run_updates = 0
        for _seg_id, take_id, applied in take_specs:
            with env["database"].immediate_session() as session:
                take = session.get(AudioTake, take_id)
                assert take is not None
                with _SqlRecorder(env["database"].engine) as rec:
                    record_audio_version_take(session, env["run_id"], take, applied=applied)
                    session.flush()
                per_take_sql.append(len(rec.statements))
                per_take_bytes.append(rec.write_param_bytes)
                total_run_updates += rec.generation_run_updates

        # Constant SQL count, zero generation_runs updates, constant bounded write bytes.
        assert total_run_updates == 0
        assert set(per_take_sql) == {per_take_sql[0]}
        assert per_take_sql[0] <= 6
        assert max(per_take_bytes) < 512
        assert max(per_take_bytes[:20]) == max(per_take_bytes[-20:])

        with env["database"].immediate_session() as session:
            run = session.get(GenerationRun, env["run_id"])
            assert run is not None
            assert json.dumps(run.audio_version_json, sort_keys=True) == header_after_init

            summary = audio_version_summary(run)
            assert summary is not None
            assert summary["target_count"] == 240
            assert summary["generated_count"] == 220
            assert summary["applied_count"] == 176
            assert summary["remaining_count"] == 20

            # Later applied=False update preserves prior applied_take_id & applied_take_revision!
            applied_seg, first_applied_take_id, was_applied = take_specs[1]
            assert was_applied is True
            later_take = _create_take(
                session, env, applied_seg, applied=False, suffix="-later-unapplied"
            )
            record_audio_version_take(session, env["run_id"], later_take, applied=False)
            assert audio_version_generated_take_ids(run)[applied_seg] == later_take.id
            assert audio_version_take_ids(run, "after")[applied_seg] == later_take.id
            assert audio_version_applied_take_ids(run)[applied_seg] == first_applied_take_id

            # Error: non-target segment.
            non_target_take = _create_take(
                session, env, non_targets[0], applied=False, suffix="-nontarget"
            )
            with pytest.raises(ValueError, match="The produced take is outside the recast targets."):
                record_audio_version_take(session, env["run_id"], non_target_take, applied=False)

            # Error: non-completed take.
            failed_take = _create_take(
                session, env, targets[225], applied=False, status="failed", suffix="-failed"
            )
            with pytest.raises(
                ValueError, match="Only successfully published audio belongs in a recast version."
            ):
                record_audio_version_take(session, env["run_id"], failed_take, applied=False)

            # Error: deleted artifact.
            del_art_take = _create_take(
                session,
                env,
                targets[226],
                applied=False,
                artifact_state="deleted",
                suffix="-delart",
            )
            with pytest.raises(
                ValueError, match="Only successfully published audio belongs in a recast version."
            ):
                record_audio_version_take(session, env["run_id"], del_art_take, applied=False)

            # No-op: foreign run & frozen run.
            foreign_take = _create_take(
                session,
                env,
                targets[227],
                run_id=env["root_id"],
                applied=False,
                suffix="-foreign",
            )
            record_audio_version_take(session, env["run_id"], foreign_take, applied=True)
            assert targets[227] not in (audio_version_generated_take_ids(run) or {})

            run.status = "completed"
            session.get(Job, env["job_id"]).status = "succeeded"
            session.flush()
            late_valid = _create_take(session, env, targets[228], applied=False, suffix="-frozen")
            record_audio_version_take(session, env["run_id"], late_valid, applied=True)
            assert targets[228] not in (audio_version_generated_take_ids(run) or {})
    finally:
        env["database"].dispose()


# ---------------------------------------------------------------------------
# R8 + R10: Batched _undo_preview on 520+ segments (v2 and legacy v1) + safety
# ---------------------------------------------------------------------------


def test_r8_batched_undo_preview_query_bounds_v2_and_v1(tmp_path: Path) -> None:
    missing_indices = set(range(0, 20))  # 20 applied segments with before_take_id=None
    env = _seed_recast_fixture(
        tmp_path, segment_count=520, missing_baseline_indices=missing_indices
    )
    try:
        with env["database"].immediate_session() as session:
            run = session.get(GenerationRun, env["run_id"])
            assert run is not None
            initialize_audio_version(
                session,
                run,
                env["baseline_take_ids"],
                env["segment_ids"],
                [{"key": "speaker:narrator", "label": "Narrator"}],
            )
            for idx, seg_id in enumerate(env["segment_ids"]):
                take = _create_take(session, env, seg_id, applied=True, suffix=f"-u{idx}")
                record_audio_version_take(session, env["run_id"], take, applied=True)
            run.status = "completed"
            session.get(Job, env["job_id"]).status = "succeeded"

        # 1. Measure v2 batched _undo_preview on 520 applied segments.
        with env["database"].session() as session:
            with _SqlRecorder(env["database"].engine) as rec_v2:
                preview_v2 = preview_audio_version_undo(session, env["run_id"])
            assert preview_v2["blocked_reason"] is None
            assert preview_v2["restore_count"] == 520
            # 520 applied -> ceil(520/500)=2 chunks per batch (< 20 SQL statements total!).
            assert len(rec_v2.statements) <= 20, f"Too many SQL statements: {len(rec_v2.statements)}"
            assert all("settings_snapshot_json" not in stmt for stmt in rec_v2.statements)
            updates = audio_version_undo_updates(
                session, env["run_id"], preview_v2["selection_hash"]
            )
            assert len(updates) == 520
            none_restores = [seg_id for seg_id, take_id, _rev in updates if take_id is None]
            assert len(none_restores) == 20

        # 2. Convert same run into legacy v1 manifest (no rows in normalized table)
        #    and verify batched _undo_preview ALSO runs in bounded SQL queries.
        with env["database"].immediate_session() as session:
            run = session.get(GenerationRun, env["run_id"])
            assert run is not None
            seg_table = generation_audio_version_segments_table
            rows = session.execute(
                select(
                    seg_table.c.segment_id,
                    seg_table.c.before_take_id,
                    seg_table.c.generated_take_id,
                    seg_table.c.applied_take_id,
                    seg_table.c.applied_take_revision,
                ).where(seg_table.c.run_id == run.id)
            ).all()
            v1_manifest = {
                "version": 1,
                "kind": "recast",
                "selectors": [{"key": "speaker:narrator", "label": "Narrator"}],
                "target_segment_ids": list(env["segment_ids"]),
                "before_take_ids": {str(s): str(b) for s, b, _g, _a, _r in rows if b is not None},
                "after_take_ids": {
                    str(s): str(g or b) for s, b, g, _a, _r in rows if (g or b) is not None
                },
                "generated_take_ids": {str(s): str(g) for s, _b, g, _a, _r in rows if g is not None},
                "applied_take_ids": {str(s): str(a) for s, _b, _g, a, _r in rows if a is not None},
                "applied_take_revisions": {
                    str(s): int(r)
                    for s, _b, _g, a, r in rows
                    if a is not None and r is not None
                },
                "undone": False,
            }
            run.audio_version_json = v1_manifest
            session.execute(seg_table.delete().where(seg_table.c.run_id == run.id))

        with env["database"].session() as session:
            with _SqlRecorder(env["database"].engine) as rec_v1:
                preview_v1 = preview_audio_version_undo(session, env["run_id"])
            assert preview_v1["blocked_reason"] is None
            assert preview_v1["restore_count"] == 520
            assert len(rec_v1.statements) <= 20, f"Too many SQL statements: {len(rec_v1.statements)}"
            assert all("settings_snapshot_json" not in stmt for stmt in rec_v1.statements)
    finally:
        env["database"].dispose()


@pytest.mark.parametrize("manifest_version", [2, 1])
@pytest.mark.parametrize(
    "scenario,expected_reason",
    [
        ("deleted_baseline_take", "The baseline audio is no longer available."),
        ("deleted_baseline_artifact", "The baseline audio is no longer available."),
        (
            "deleted_segment",
            "Audio selection changed after this recast; undo would replace a manual choice.",
        ),
        (
            "removed_segment",
            "Audio selection changed after this recast; undo would replace a manual choice.",
        ),
        (
            "manual_reselection",
            "Audio selection changed after this recast; undo would replace a manual choice.",
        ),
        ("active_plan_changed", "The active speech plan changed after this recast."),
        ("running_job", "Wait for recast generation to finish before undoing its audio."),
        ("segment_revision_drift", None),
    ],
)
def test_r8_r10_undo_safety_preserves_immutable_pins_on_deletes_and_drift(
    tmp_path: Path, manifest_version: int, scenario: str, expected_reason: str | None
) -> None:
    """Deleting a baseline take/segment or drifting revisions blocks undo on v2 and legacy v1."""
    env = _seed_recast_fixture(tmp_path, segment_count=2)
    try:
        with env["database"].immediate_session() as session:
            run = session.get(GenerationRun, env["run_id"])
            assert run is not None
            if manifest_version == 2:
                initialize_audio_version(
                    session,
                    run,
                    env["baseline_take_ids"],
                    env["segment_ids"],
                    [{"key": "speaker:narrator", "label": "Narrator"}],
                )
            else:
                before_clones: dict[str, str] = {}
                for seg_id, src_id in env["baseline_take_ids"].items():
                    src = session.get(AudioTake, src_id)
                    assert src is not None
                    clone = AudioTake(
                        generation_segment_id=seg_id,
                        generation_run_id=run.id,
                        artifact_id=src.artifact_id,
                        parent_take_id=src.id,
                        kind=src.kind,
                        status=src.status,
                        settings_hash=src.settings_hash,
                        duration_ms=src.duration_ms,
                        is_active=False,
                    )
                    session.add(clone)
                    session.flush()
                    before_clones[seg_id] = clone.id
                run.audio_version_json = {
                    "version": 1,
                    "kind": "recast",
                    "selectors": [{"key": "speaker:narrator", "label": "Narrator"}],
                    "target_segment_ids": list(env["segment_ids"]),
                    "before_take_ids": dict(before_clones),
                    "after_take_ids": dict(before_clones),
                    "generated_take_ids": {},
                    "applied_take_ids": {},
                    "applied_take_revisions": {},
                    "undone": False,
                }
                run.has_audio_version = True

            applied_take = _create_take(session, env, env["segment_ids"][0], applied=True)
            record_audio_version_take(session, env["run_id"], applied_take, applied=True)
            run.status = "completed"
            session.get(Job, env["job_id"]).status = "succeeded"
            baseline_clone_id = audio_version_take_ids(run, "before")[env["segment_ids"][0]]

        with env["database"].immediate_session() as session:
            preview_ok = preview_audio_version_undo(session, env["run_id"])
            assert preview_ok["blocked_reason"] is None and preview_ok["restore_count"] == 1

            if scenario == "deleted_baseline_take":
                session.delete(session.get(AudioTake, baseline_clone_id))
                session.flush()
                # Pinned before_take_id must still be present (not SET NULL).
                if manifest_version == 2:
                    seg_table = generation_audio_version_segments_table
                    pinned = session.scalar(
                        select(seg_table.c.before_take_id).where(
                            seg_table.c.run_id == env["run_id"],
                            seg_table.c.segment_id == env["segment_ids"][0],
                        )
                    )
                    assert pinned == baseline_clone_id
                else:
                    run_row = session.get(GenerationRun, env["run_id"])
                    assert run_row is not None and run_row.audio_version_json is not None
                    assert (
                        run_row.audio_version_json["before_take_ids"][env["segment_ids"][0]]
                        == baseline_clone_id
                    )
            elif scenario == "deleted_baseline_artifact":
                clone = session.get(AudioTake, baseline_clone_id)
                assert clone is not None and clone.artifact_id is not None
                session.get(Artifact, clone.artifact_id).state = "deleted"
            elif scenario == "deleted_segment":
                session.execute(
                    text("DELETE FROM generation_segments WHERE id = :seg_id"),
                    {"seg_id": env["segment_ids"][0]},
                )
            elif scenario == "removed_segment":
                seg = plan_blocks.block_in_revision(
                    session, env["revision_id"], env["segment_ids"][0]
                )
                assert seg is not None
                seg.removed = True
            elif scenario == "manual_reselection":
                take = session.get(AudioTake, applied_take.id)
                assert take is not None
                take.revision += 1
            elif scenario == "active_plan_changed":
                plan = session.get(GenerationPlan, env["plan_id"])
                assert plan is not None
                plan.active_revision_id = "other-revision"
            elif scenario == "running_job":
                job = session.get(Job, env["job_id"])
                assert job is not None
                job.status = "running"
            elif scenario == "segment_revision_drift":
                seg = plan_blocks.block_in_revision(
                    session, env["revision_id"], env["segment_ids"][0]
                )
                assert seg is not None
                seg.revision += 1

            session.flush()
            refreshed = preview_audio_version_undo(session, env["run_id"])
            if scenario == "segment_revision_drift":
                assert refreshed["blocked_reason"] is None
                assert refreshed["restore_count"] == 1
                assert refreshed["selection_hash"] != preview_ok["selection_hash"]
                with pytest.raises(RevisionConflict, match="changed after the undo preview"):
                    audio_version_undo_updates(session, env["run_id"], preview_ok["selection_hash"])
            else:
                assert refreshed["blocked_reason"] == expected_reason
                assert refreshed["restore_count"] == 0
                with pytest.raises(RevisionConflict):
                    audio_version_undo_updates(session, env["run_id"], preview_ok["selection_hash"])
    finally:
        env["database"].dispose()


def test_r10_legacy_v1_run_generation_pause_resume_reuse_and_manual_override(
    recast_case: dict[str, Any],
) -> None:
    """Exercise run_generation pause/resume, v1 generated-take reuse, and manual override."""
    from pydub import AudioSegment

    from pandrator.web.generation_recast_workspace import start_recast_in_session
    from pandrator.web.tts_providers import TtsCapabilities
    from tests.test_generation_recast import prepare, record

    case = recast_case
    record(case)
    prepared = prepare(case, selector_keys=["character:fred", "narrator"], force=True)
    assert prepared["preview"]["blocked_reason"] is None
    targets = list(prepared["target_segment_ids"])
    assert len(targets) >= 2

    database = case["services"]["database"]
    generation = case["services"]["generation"]
    with database.immediate_session() as session:
        started = start_recast_in_session(
            generation,
            session,
            case["session_id"],
            prepared,
            prepared["preview"]["selection_hash"],
        )
        run = session.get(GenerationRun, started["id"])
        assert run is not None
        # Convert the initialized run into a pure legacy v1 manifest with zero
        # normalized rows so run_generation exercises the legacy v1 execution &
        # chunked resume branch (workflow_generation_execution.py).
        before_map = audio_version_take_ids(run, "before") or {}
        run.audio_version_json = {
            "version": 1,
            "kind": "recast",
            "selectors": list((run.audio_version_json or {}).get("selectors") or []),
            "target_segment_ids": list(targets),
            "before_take_ids": dict(before_map),
            "after_take_ids": dict(before_map),
            "generated_take_ids": {},
            "applied_take_ids": {},
            "applied_take_revisions": {},
            "undone": False,
        }
        session.execute(
            generation_audio_version_segments_table.delete().where(
                generation_audio_version_segments_table.c.run_id == run.id
            )
        )
        run.pause_requested = True
        session.get(Job, run.job_id).status = "running"

    handlers = case["services"]["workflow_handlers"]
    calls: list[str] = []

    def synthesize(text: str, _settings: Any, **_kwargs: Any) -> AudioSegment:
        calls.append(text)
        return AudioSegment.silent(duration=40)

    payload = {
        "generation_run_id": started["id"],
        "segment_ids": targets,
        "operation": "regenerate",
    }
    manual_target = targets[1]
    applied_target = targets[0]
    with (
        patch.object(handlers.tts_providers, "synthesize", side_effect=synthesize),
        patch.object(
            handlers.tts_providers,
            "synthesis_capabilities",
            return_value=TtsCapabilities(default_batch_size=1, max_batch_size=1),
        ),
    ):
        # 1. Pause before generating any takes on legacy v1.
        paused = handlers.run_generation(payload, lambda *_args: None, threading.Event())
        assert paused["status"] == "paused" and calls == []
        with database.immediate_session() as session:
            run = session.get(GenerationRun, started["id"])
            assert run is not None
            assert audio_version_generated_take_ids(run) == {}
            run.pause_requested = False
            # Simulate a manual selection override on manual_target before resume publishes.
            manual_active = session.scalar(
                select(AudioTake).where(
                    AudioTake.generation_segment_id == manual_target,
                    AudioTake.is_active.is_(True),
                )
            )
            assert manual_active is not None
            manual_active.revision += 1
            manual_active_id = manual_active.id

        # 2. Resume generates all targets, applies uncontested targets, and preserves
        #    the manual choice on manual_target while recording its after take.
        resumed = handlers.run_generation(
            {**payload, "operation": "resume"}, lambda *_args: None, threading.Event()
        )
        assert resumed["generated"] == len(targets) and resumed["skipped"] == 0
        assert resumed["status"] == "completed" and resumed["remaining"] == 0
        assert len(calls) >= len(targets)

        with database.immediate_session() as session:
            run = session.get(GenerationRun, started["id"])
            assert run is not None and run.audio_version_json is not None
            assert run.audio_version_json["version"] == 1
            assert (
                session.scalars(
                    select(generation_audio_version_segments_table.c.segment_id).where(
                        generation_audio_version_segments_table.c.run_id == run.id
                    )
                ).all()
                == []
            )
            generated_ids = audio_version_generated_take_ids(run) or {}
            applied_ids = audio_version_applied_take_ids(run) or {}
            after_ids = audio_version_take_ids(run, "after") or {}
            assert set(generated_ids) == set(targets)
            assert applied_target in applied_ids
            assert manual_target not in applied_ids
            assert after_ids[manual_target] == generated_ids[manual_target]
            # Manual selection remained active on manual_target.
            current_manual = session.scalar(
                select(AudioTake).where(
                    AudioTake.generation_segment_id == manual_target,
                    AudioTake.is_active.is_(True),
                )
            )
            assert current_manual is not None and current_manual.id == manual_active_id
            run.status = "paused"

        # 3. Second resume hits the legacy v1 chunked generated-take reuse branch
        #    and skips every target without calling synthesize again.
        call_count = len(calls)
        repeated = handlers.run_generation(
            {**payload, "operation": "resume"}, lambda *_args: None, threading.Event()
        )
        assert repeated["generated"] == 0 and repeated["skipped"] == len(targets)
        assert repeated["status"] == "completed" and len(calls) == call_count


# ---------------------------------------------------------------------------
# R9 + R10: End-to-end assembly, coverage, comparison export, fail-closed,
# legacy v1 bit-for-bit selection_hash & safety, and delete_run CASCADE
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("manifest_version", [2, 1])
def test_r9_r10_v2_and_legacy_v1_end_to_end_readers_exports_undo_and_delete(
    tmp_path: Path, manifest_version: int
) -> None:
    env = _seed_recast_fixture(tmp_path, segment_count=3, write_wav_files=True)
    try:
        s0, s1, s2 = env["segment_ids"]
        with env["database"].immediate_session() as session:
            run = session.get(GenerationRun, env["run_id"])
            assert run is not None
            if manifest_version == 2:
                initialize_audio_version(
                    session,
                    run,
                    env["baseline_take_ids"],
                    [s0, s1],
                    [{"key": "speaker:narrator", "label": "Narrator"}],
                )
            else:
                # Build a pure legacy v1 manifest with 0 normalized rows.
                before_clones: dict[str, str] = {}
                for seg_id, src_id in env["baseline_take_ids"].items():
                    src = session.get(AudioTake, src_id)
                    assert src is not None
                    clone = AudioTake(
                        generation_segment_id=seg_id,
                        generation_run_id=run.id,
                        artifact_id=src.artifact_id,
                        parent_take_id=src.id,
                        kind=src.kind,
                        status=src.status,
                        settings_hash=src.settings_hash,
                        duration_ms=src.duration_ms,
                        is_active=False,
                    )
                    session.add(clone)
                    session.flush()
                    before_clones[seg_id] = clone.id
                run.audio_version_json = {
                    "version": 1,
                    "kind": "recast",
                    "selectors": [{"key": "speaker:narrator", "label": "Narrator"}],
                    "target_segment_ids": [s0, s1],
                    "before_take_ids": dict(before_clones),
                    "after_take_ids": dict(before_clones),
                    "generated_take_ids": {},
                    "applied_take_ids": {},
                    "applied_take_revisions": {},
                    "undone": False,
                }
                run.has_audio_version = True

            t0 = _create_take(session, env, s0, applied=True, write_wav_files=True, suffix="-0")
            t1 = _create_take(session, env, s1, applied=False, write_wav_files=True, suffix="-1")
            record_audio_version_take(session, env["run_id"], t0, applied=True)
            record_audio_version_take(session, env["run_id"], t1, applied=False)
            session.get(Job, env["job_id"]).status = "succeeded"

        status, remaining = finalize_generation_run(
            env["database"],
            run_id=env["run_id"],
            output_run_id=env["run_id"],
            plan_revision_id=env["revision_id"],
            operation="regenerate",
            repair_requested=False,
        )
        assert (status, remaining) == ("completed", 0)

        with env["database"].session() as session:
            run = session.get(GenerationRun, env["run_id"])
            assert run is not None
            assert is_recast_audio_version(run) is True
            assert audio_version_target_segment_ids(run) == [s0, s1]
            assert audio_version_generated_take_ids(run) == {s0: t0.id, s1: t1.id}
            assert audio_version_applied_take_ids(run) == {s0: t0.id}

            # Assembly selection (before & after).
            before_sel, before_rows = audio_version_assembly_selection(
                session, env["session_id"], run, "before"
            )
            after_sel, after_rows = audio_version_assembly_selection(
                session, env["session_id"], run, "after"
            )
            assert before_sel is not None and len(before_rows) == 3
            assert after_sel is not None and len(after_rows) == 3
            assert after_sel["audio_version_take_ids"][s0] == t0.id
            assert after_sel["audio_version_take_ids"][s1] == t1.id
            assert after_sel["audio_version_take_ids"][s2] == before_sel["audio_version_take_ids"][s2]

            # Coverage (before & after).
            cov_before = get_generation_run_coverage(
                env["database"], env["run_id"], audio_version_side="before"
            )
            cov_after = get_generation_run_coverage(
                env["database"], env["run_id"], audio_version_side="after"
            )
            assert cov_before["effective_audio_count"] == 3
            assert cov_before["inherited_audio_count"] == 3
            assert cov_before["generated_audio_count"] == 0
            assert cov_before["export_ready"] is True
            assert cov_after["effective_audio_count"] == 3
            assert cov_after["generated_audio_count"] == 2
            assert cov_after["inherited_audio_count"] == 1
            assert cov_after["export_ready"] is True

            # Verify bit-for-bit v1 selection_hash parity against pre-change snapshot structure.
            preview = preview_audio_version_undo(session, env["run_id"])
            assert preview["blocked_reason"] is None and preview["restore_count"] == 1
            if manifest_version == 1:
                seg0 = plan_blocks.block_in_revision(session, env["revision_id"], s0)
                active_t0 = session.get(AudioTake, t0.id)
                active_art0 = session.get(Artifact, active_t0.artifact_id)
                base_id0 = run.audio_version_json["before_take_ids"][s0]
                base_t0 = session.get(AudioTake, base_id0)
                base_art0 = session.get(Artifact, base_t0.artifact_id)
                expected_v1_snapshot = {
                    "run_id": run.id,
                    "run_status": run.status,
                    "job_id": run.job_id,
                    "job_status": "succeeded",
                    "plan_id": env["plan_id"],
                    "active_revision_id": env["revision_id"],
                    "plan_revision_id": env["revision_id"],
                    "manifest": run.audio_version_json,
                    "segments": [
                        {
                            "id": s0,
                            "revision": seg0.revision,
                            "plan_revision_id": seg0.plan_revision_id,
                            "removed": seg0.removed,
                            "active": [
                                {
                                    "id": active_t0.id,
                                    "revision": active_t0.revision,
                                    "artifact_id": active_t0.artifact_id,
                                    "status": active_t0.status,
                                    "artifact_state": active_art0.state,
                                }
                            ],
                            "baseline_id": base_id0,
                            "baseline_revision": base_t0.revision,
                            "baseline_artifact_id": base_art0.id,
                            "baseline_artifact_state": base_art0.state,
                            "baseline_artifact_path": base_art0.relative_path,
                            "baseline_status": base_t0.status,
                        }
                    ],
                }
                assert preview["selection_hash"] == stable_hash(expected_v1_snapshot)

        # Comparison export prepare + revalidate (before & after).
        prepared = prepare_comparison_export(
            env["database"],
            env["paths"],
            env["session_id"],
            {
                "output_format": "wav",
                "gap_ms": 200,
                "clips": [
                    {
                        "generation_run_id": env["run_id"],
                        "segment_id": s0,
                        "audio_version_side": "before",
                    },
                    {
                        "generation_run_id": env["run_id"],
                        "segment_id": s0,
                        "audio_version_side": "after",
                    },
                ],
            },
        )
        with env["database"].session() as session:
            revalidate_comparison_export_in_session(session, prepared)

        # Undo restores only applied take (s0) and leaves manifest intact.
        gen_service = GenerationService(
            env["database"], JobQueue(env["database"]), WorkspaceSettingsService(env["database"])
        )
        with env["database"].immediate_session() as session:
            preview = preview_audio_version_undo(session, env["run_id"])
            updates = audio_version_undo_updates(session, env["run_id"], preview["selection_hash"])
            assert len(updates) == 1 and updates[0][0] == s0
            for seg_id, take_id, seg_rev in updates:
                gen_service.select_take_in_session(session, seg_id, take_id, seg_rev)
            mark_audio_version_undone(session, env["run_id"])

        with env["database"].session() as session:
            run = session.get(GenerationRun, env["run_id"])
            assert run is not None
            assert audio_version_summary(run)["undone"] is True
            assert preview_audio_version_undo(session, env["run_id"])["restore_count"] == 0

        # Deleting the recast run cascades generation_audio_version_segments cleanly.
        gen_service.delete_run(env["run_id"])
        with env["database"].session() as session:
            remaining_rows = session.scalars(
                select(generation_audio_version_segments_table.c.segment_id).where(
                    generation_audio_version_segments_table.c.run_id == env["run_id"]
                )
            ).all()
            assert remaining_rows == []
    finally:
        env["database"].dispose()


def test_r9_comparison_export_fails_closed_when_has_audio_version_true_and_json_none(
    tmp_path: Path,
) -> None:
    env = _seed_recast_fixture(tmp_path, segment_count=2, write_wav_files=True)
    try:
        s0 = env["segment_ids"][0]
        with env["database"].immediate_session() as session:
            run = session.get(GenerationRun, env["run_id"])
            assert run is not None
            run.status = "completed"
            session.get(Job, env["job_id"]).status = "succeeded"
            run.has_audio_version = True
            run.audio_version_json = None

        with pytest.raises(
            ValueError,
            match="The selected generation run has an invalid audio-version selection.",
        ):
            prepare_comparison_export(
                env["database"],
                env["paths"],
                env["session_id"],
                {
                    "output_format": "wav",
                    "gap_ms": 200,
                    "clips": [
                        {
                            "generation_run_id": env["run_id"],
                            "segment_id": s0,
                            "audio_version_side": "after",
                        }
                    ],
                },
            )
    finally:
        env["database"].dispose()


# ---------------------------------------------------------------------------
# Migration 0097: Upgrade, idempotency, lossless downgrade, re-upgrade, guard
# ---------------------------------------------------------------------------


def test_migration_0097_upgrade_idempotency_lossless_downgrade_and_reupgrade(
    tmp_path: Path,
) -> None:
    assert SCHEMA_HEAD == "0097_recast_audio_version_segments"
    env = _seed_recast_fixture(tmp_path, segment_count=4, missing_baseline_indices={2})
    db_path = env["paths"].database
    s0, s1, s2, s3 = env["segment_ids"]
    env["database"].dispose()

    cfg = _alembic_config(db_path)

    # 1. Fresh DB has zero unindexed FKs and passes PRAGMA foreign_key_check.
    assert _unindexed_foreign_keys(db_path) == []
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        plan_lines = " ".join(
            str(row[3])
            for row in conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT segment_id, applied_take_id, applied_take_revision, before_take_id "
                "FROM generation_audio_version_segments "
                "WHERE run_id = 'r1' AND applied_take_id IS NOT NULL "
                "ORDER BY segment_id"
            ).fetchall()
        )
        assert "ix_generation_audio_version_segments_run_applied" in plan_lines
        assert "USE TEMP B-TREE" not in plan_lines.upper()

    # 2. Downgrade to 0096, insert a legacy v1 run, then upgrade back to 0097.
    command.downgrade(cfg, "0096_generation_read_summary_columns")
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0096_generation_read_summary_columns",
        )
        assert (
            conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='generation_audio_version_segments'"
            ).fetchone()
            is None
        )

    command.upgrade(cfg, "head")
    assert _unindexed_foreign_keys(db_path) == []

    # 3. Populate one rich v2 recast run (custom target order, partial baseline,
    #    applied + unapplied takes, non-target baseline) AND one legacy v1 run.
    database = Database(db_path)
    try:
        with database.immediate_session() as session:
            # v2 run (active).
            v2_run = session.get(GenerationRun, env["run_id"])
            assert v2_run is not None
            custom_targets = [s2, s0, s1]  # s3 is non-target with baseline; s2 has no baseline.
            initialize_audio_version(
                session,
                v2_run,
                env["baseline_take_ids"],
                custom_targets,
                [{"key": "character:alice", "label": "Alice"}],
            )
            t0 = _create_take(session, env, s0, applied=True, suffix="-m0")
            t1 = _create_take(session, env, s1, applied=False, suffix="-m1")
            t2 = _create_take(session, env, s2, applied=True, suffix="-m2")
            record_audio_version_take(session, v2_run.id, t0, applied=True)
            record_audio_version_take(session, v2_run.id, t1, applied=False)
            record_audio_version_take(session, v2_run.id, t2, applied=True)
            v2_run.status = "completed"
            session.get(Job, env["job_id"]).status = "succeeded"

            expected_before = audio_version_take_ids(v2_run, "before")
            expected_after = audio_version_take_ids(v2_run, "after")
            expected_generated = audio_version_generated_take_ids(v2_run)
            expected_applied = audio_version_applied_take_ids(v2_run)
            expected_summary = audio_version_summary(v2_run)

            # Second v2 run marked undone=True.
            v2_undone_run = GenerationRun(
                session_id=env["session_id"],
                plan_revision_id=env["revision_id"],
                sequence_number=3,
                operation="regenerate",
                status="completed",
                settings_snapshot_json={"tts": {"service": "openai_tts"}},
            )
            session.add(v2_undone_run)
            session.flush()
            initialize_audio_version(
                session,
                v2_undone_run,
                {s0: env["baseline_take_ids"][s0]},
                [s0],
                [{"key": "character:bob", "label": "Bob"}],
            )
            mark_audio_version_undone(session, v2_undone_run.id)
            v2_undone_id = v2_undone_run.id

            # Legacy v1 run alongside v2 runs.
            legacy_v1_manifest = {
                "version": 1,
                "kind": "recast",
                "selectors": [{"key": "narrator", "label": "Narrator"}],
                "target_segment_ids": [s0],
                "before_take_ids": {s0: env["baseline_take_ids"][s0]},
                "after_take_ids": {s0: env["baseline_take_ids"][s0]},
                "generated_take_ids": {},
                "applied_take_ids": {},
                "applied_take_revisions": {},
                "undone": False,
            }
            v1_run = GenerationRun(
                session_id=env["session_id"],
                plan_revision_id=env["revision_id"],
                sequence_number=4,
                operation="regenerate",
                status="completed",
                settings_snapshot_json={"tts": {"service": "openai_tts"}},
                audio_version_json=legacy_v1_manifest,
            )
            session.add(v1_run)
            session.flush()
            v1_run_id = v1_run.id

        # 4. Re-run 0097.upgrade() directly to prove strict idempotency.
        mig0097 = _load_migration_0097()
        with (
            database.engine.begin() as conn,
            Operations.context(MigrationContext.configure(conn)),
        ):
            mig0097.upgrade()
    finally:
        database.dispose()

    # 5. Downgrade to 0096 -> losslessly re-materializes v2 runs into v1 JSON!
    command.downgrade(cfg, "0096_generation_read_summary_columns")
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0096_generation_read_summary_columns",
        )
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert (
            conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='generation_audio_version_segments'"
            ).fetchone()
            is None
        )
        raw_v2 = conn.execute(
            "SELECT audio_version_json FROM generation_runs WHERE id = ?",
            (env["run_id"],),
        ).fetchone()[0]
        materialized = json.loads(raw_v2)
        assert materialized == {
            "version": 1,
            "kind": "recast",
            "selectors": [{"key": "character:alice", "label": "Alice"}],
            "target_segment_ids": custom_targets,
            "before_take_ids": expected_before,
            "after_take_ids": expected_after,
            "generated_take_ids": expected_generated,
            "applied_take_ids": expected_applied,
            "applied_take_revisions": {s0: t0.revision, s2: t2.revision},
            "undone": False,
        }

        raw_undone = json.loads(
            conn.execute(
                "SELECT audio_version_json FROM generation_runs WHERE id = ?",
                (v2_undone_id,),
            ).fetchone()[0]
        )
        assert raw_undone["version"] == 1
        assert raw_undone["undone"] is True
        assert raw_undone["target_segment_ids"] == [s0]

        raw_legacy = json.loads(
            conn.execute(
                "SELECT audio_version_json FROM generation_runs WHERE id = ?",
                (v1_run_id,),
            ).fetchone()[0]
        )
        assert raw_legacy == legacy_v1_manifest

    # 6. Re-upgrade cleanly back to head (0097) and verify re-materialized v1 run works.
    command.upgrade(cfg, "head")
    assert _unindexed_foreign_keys(db_path) == []
    reopened = Database(db_path)
    try:
        with reopened.session() as session:
            run = session.get(GenerationRun, env["run_id"])
            assert run is not None
            assert audio_version_summary(run) == expected_summary
            assert audio_version_target_segment_ids(run) == custom_targets
            assert audio_version_take_ids(run, "before") == expected_before
            assert audio_version_take_ids(run, "after") == expected_after
            preview = preview_audio_version_undo(session, run.id)
            assert preview["blocked_reason"] is None and preview["restore_count"] == 2
    finally:
        reopened.dispose()


def test_migration_0097_rejects_mismatched_preexisting_table_or_index(tmp_path: Path) -> None:
    env = _seed_recast_fixture(tmp_path, segment_count=1)
    db_path = env["paths"].database
    env["database"].dispose()

    cfg = _alembic_config(db_path)
    command.downgrade(cfg, "0096_generation_read_summary_columns")

    # 1. Wrong columns trigger RuntimeError.
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "CREATE TABLE generation_audio_version_segments (run_id VARCHAR(36) PRIMARY KEY)"
        )
        conn.commit()
    with pytest.raises(RuntimeError, match="does not match the migration schema"):
        command.upgrade(cfg, "head")

    # 2. Swapped PK column order (segment_id, run_id) triggers RuntimeError.
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("DROP TABLE generation_audio_version_segments")
        conn.execute(
            "CREATE TABLE generation_audio_version_segments ("
            "run_id VARCHAR(36) NOT NULL, "
            "segment_id VARCHAR(36) NOT NULL, "
            "is_target BOOLEAN NOT NULL, "
            "target_ordinal INTEGER, "
            "before_take_id VARCHAR(36), "
            "generated_take_id VARCHAR(36), "
            "applied_take_id VARCHAR(36), "
            "applied_take_revision INTEGER, "
            "PRIMARY KEY (segment_id, run_id), "
            "FOREIGN KEY(run_id) REFERENCES generation_runs (id) ON DELETE CASCADE)"
        )
        conn.commit()
    with pytest.raises(RuntimeError, match="constraints do not match the migration schema"):
        command.upgrade(cfg, "head")

    # 3. Missing ON DELETE CASCADE on run_id FK triggers RuntimeError.
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("DROP TABLE generation_audio_version_segments")
        conn.execute(
            "CREATE TABLE generation_audio_version_segments ("
            "run_id VARCHAR(36) NOT NULL, "
            "segment_id VARCHAR(36) NOT NULL, "
            "is_target BOOLEAN NOT NULL, "
            "target_ordinal INTEGER, "
            "before_take_id VARCHAR(36), "
            "generated_take_id VARCHAR(36), "
            "applied_take_id VARCHAR(36), "
            "applied_take_revision INTEGER, "
            "PRIMARY KEY (run_id, segment_id), "
            "FOREIGN KEY(run_id) REFERENCES generation_runs (id))"
        )
        conn.commit()
    with pytest.raises(RuntimeError, match="constraints do not match the migration schema"):
        command.upgrade(cfg, "head")

    # 4. Drop bogus table, upgrade cleanly, then test index mismatches (non-partial,
    #    wrong WHERE predicate, unique, wrong columns).
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("DROP TABLE generation_audio_version_segments")
        conn.commit()
    command.upgrade(cfg, "head")

    bad_index_ddls = [
        # Non-partial index (missing WHERE applied_take_id IS NOT NULL).
        "CREATE INDEX ix_generation_audio_version_segments_run_applied "
        "ON generation_audio_version_segments (run_id, segment_id)",
        # Wrong WHERE predicate.
        "CREATE INDEX ix_generation_audio_version_segments_run_applied "
        "ON generation_audio_version_segments (run_id, segment_id) "
        "WHERE generated_take_id IS NOT NULL",
        # Wrong columns.
        "CREATE INDEX ix_generation_audio_version_segments_run_applied "
        "ON generation_audio_version_segments (run_id, applied_take_id) "
        "WHERE applied_take_id IS NOT NULL",
        # Unique index instead of non-unique.
        "CREATE UNIQUE INDEX ix_generation_audio_version_segments_run_applied "
        "ON generation_audio_version_segments (run_id, segment_id) "
        "WHERE applied_take_id IS NOT NULL",
    ]
    mig0097 = _load_migration_0097()
    for bad_ddl in bad_index_ddls:
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("DROP INDEX ix_generation_audio_version_segments_run_applied")
            conn.execute(bad_ddl)
            conn.commit()
        database = Database(db_path)
        try:
            with (
                pytest.raises(RuntimeError, match="index does not match the migration schema"),
                database.engine.begin() as conn,
                Operations.context(MigrationContext.configure(conn)),
            ):
                mig0097.upgrade()
        finally:
            database.dispose()


def test_migration_0097_downgrade_refuses_orphaned_rows_without_valid_v2_header(
    tmp_path: Path,
) -> None:
    env = _seed_recast_fixture(tmp_path, segment_count=2)
    db_path = env["paths"].database
    s0 = env["segment_ids"][0]
    run_id = env["run_id"]
    with env["database"].immediate_session() as session:
        run = session.get(GenerationRun, run_id)
        assert run is not None
        initialize_audio_version(session, run, env["baseline_take_ids"], [s0], [])
    env["database"].dispose()

    cfg = _alembic_config(db_path)
    for bad_header in (None, json.dumps({"version": 1, "kind": "recast"}), json.dumps({"version": 2.0, "kind": "recast"})):
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                "UPDATE generation_runs SET audio_version_json = ? WHERE id = ?",
                (bad_header, run_id),
            )
            conn.commit()
        with pytest.raises(RuntimeError, match="lacks a valid version-2 header"):
            command.downgrade(cfg, "0096_generation_read_summary_columns")


# ---------------------------------------------------------------------------
# Multi-lens review regressions (F1–F10)
# ---------------------------------------------------------------------------


def test_f1_record_and_undo_never_load_job_payload_json_under_publish_generation_take(
    tmp_path: Path,
) -> None:
    from pandrator.web.generation_edit_audio import selection_guard
    from pandrator.web.output_assembly_lifecycle import mark_output_assemblies_stale
    from pandrator.web.workflow_generation_publication import (
        GenerationTakePublication,
        publish_generation_take,
    )

    env = _seed_recast_fixture(tmp_path, segment_count=60)
    try:
        targets = list(env["segment_ids"])
        with env["database"].immediate_session() as session:
            run = session.get(GenerationRun, env["run_id"])
            job = session.get(Job, env["job_id"])
            assert run is not None and job is not None
            # Realistic N-segment job payload like start_recast_in_session writes.
            job.payload_json = {
                "generation_run_id": run.id,
                "speech_plan_revision_id": env["revision_id"],
                "segment_ids": targets,
                "operation": "regenerate",
            }
            initialize_audio_version(
                session,
                run,
                env["baseline_take_ids"],
                targets,
                [{"key": "speaker:narrator", "label": "Narrator"}],
            )

        # Publish multiple takes through publish_generation_take and inspect SQL.
        per_pub_run_updates = 0
        per_pub_payload_reads = 0
        for idx in (0, 29, 59):
            seg_id = targets[idx]
            with env["database"].immediate_session() as session:
                seg = plan_blocks.block_in_revision(session, env["revision_id"], seg_id)
                orig = session.get(AudioTake, env["baseline_take_ids"][seg_id])
                assert seg is not None and orig is not None
                art_owner = resolve_artifact_ownership(session, session_id=env["session_id"])
                art = Artifact(
                    workspace_id=art_owner.workspace_id,
                    project_id=art_owner.project_id,
                    session_id=env["session_id"],
                    kind="audio",
                    role="generation_take",
                    relative_path=f"sessions/{env['session_id']}/audio/pub-{idx}.wav",
                    state="current",
                )

                class _Registry:
                    def __init__(self, artifact_row: Artifact) -> None:
                        self._artifact = artifact_row

                    def register_in_session(
                        self, db_session: Any, *_args: Any, **_kwargs: Any
                    ) -> Artifact:
                        db_session.add(self._artifact)
                        db_session.flush()
                        return self._artifact

                pub = GenerationTakePublication(
                    segment=seg,
                    session_id=env["session_id"],
                    run_id=env["run_id"],
                    output_run_id=env["run_id"],
                    recast_controls_revision=None,
                    path=Path(f"pub-{idx}.wav"),
                    kind="tts",
                    duration_ms=1000,
                    parent_ids=[],
                    parent_take_id=orig.id,
                    settings={},
                    metadata={},
                    prepared=None,
                    expected_selection=selection_guard(orig),
                    verification=None,
                )
                with _SqlRecorder(env["database"].engine) as rec:
                    publish_generation_take(
                        session,
                        _Registry(art),
                        pub,
                        usage_event_factory=None,
                        mark_stale=mark_output_assemblies_stale,
                    )
                    session.flush()
                per_pub_run_updates += rec.generation_run_updates
                per_pub_payload_reads += sum(
                    "payload_json" in stmt.lower() for stmt in rec.statements
                )

        assert per_pub_run_updates == 0
        assert per_pub_payload_reads == 0

        # Preview undo must also skip Job.payload_json completely.
        with env["database"].immediate_session() as session:
            session.get(GenerationRun, env["run_id"]).status = "completed"
            session.get(Job, env["job_id"]).status = "succeeded"
        with env["database"].session() as session:
            with _SqlRecorder(env["database"].engine) as rec:
                preview = preview_audio_version_undo(session, env["run_id"])
            assert preview["blocked_reason"] is None and preview["restore_count"] == 3
            assert not any("payload_json" in stmt.lower() for stmt in rec.statements)
    finally:
        env["database"].dispose()


@pytest.mark.parametrize("case_kind", ["missing_take", "failed_status", "null_artifact", "empty_path"])
def test_f9_negative_baseline_availability_on_init_and_undo_v2_and_v1(
    tmp_path: Path, case_kind: str
) -> None:
    # 1. initialize_audio_version rejects every unavailable baseline shape with 0 partial writes.
    env_init = _seed_recast_fixture(tmp_path / "init", segment_count=2)
    try:
        s0 = env_init["segment_ids"][0]
        with env_init["database"].immediate_session() as session:
            run = session.get(GenerationRun, env_init["run_id"])
            assert run is not None
            bmap = dict(env_init["baseline_take_ids"])
            if case_kind == "missing_take":
                bmap[s0] = "no-such-take-id"
            else:
                take = session.get(AudioTake, bmap[s0])
                assert take is not None
                if case_kind == "failed_status":
                    take.status = "failed"
                elif case_kind == "null_artifact":
                    take.artifact_id = None
                elif case_kind == "empty_path":
                    art = session.get(Artifact, take.artifact_id)
                    assert art is not None
                    art.relative_path = ""
                session.flush()
            with pytest.raises(
                ValueError,
                match="The selected baseline take is no longer available on this speech plan.",
            ):
                initialize_audio_version(session, run, bmap, [s0], [])
            assert run.audio_version_json is None
            assert (
                session.scalars(
                    select(generation_audio_version_segments_table.c.segment_id).where(
                        generation_audio_version_segments_table.c.run_id == run.id
                    )
                ).all()
                == []
            )
    finally:
        env_init["database"].dispose()

    # 2. preview_audio_version_undo blocks identically on both v2 and legacy v1.
    for version in (2, 1):
        env_undo = _seed_recast_fixture(tmp_path / f"undo-v{version}", segment_count=2)
        try:
            s0 = env_undo["segment_ids"][0]
            with env_undo["database"].immediate_session() as session:
                run = session.get(GenerationRun, env_undo["run_id"])
                assert run is not None
                initialize_audio_version(session, run, env_undo["baseline_take_ids"], [s0], [])
                applied_take = _create_take(session, env_undo, s0, applied=True)
                record_audio_version_take(session, run.id, applied_take, applied=True)
                before_id = (audio_version_take_ids(run, "before") or {})[s0]
                if version == 1:
                    run.audio_version_json = {
                        "version": 1,
                        "kind": "recast",
                        "selectors": [],
                        "target_segment_ids": [s0],
                        "before_take_ids": audio_version_take_ids(run, "before") or {},
                        "after_take_ids": audio_version_take_ids(run, "after") or {},
                        "generated_take_ids": audio_version_generated_take_ids(run) or {},
                        "applied_take_ids": audio_version_applied_take_ids(run) or {},
                        "applied_take_revisions": {s0: applied_take.revision},
                        "undone": False,
                    }
                    session.execute(
                        generation_audio_version_segments_table.delete().where(
                            generation_audio_version_segments_table.c.run_id == run.id
                        )
                    )
                run.status = "completed"
                session.get(Job, env_undo["job_id"]).status = "succeeded"
                clone = session.get(AudioTake, before_id)
                assert clone is not None
                if case_kind == "missing_take":
                    session.delete(clone)
                elif case_kind == "failed_status":
                    clone.status = "failed"
                elif case_kind == "null_artifact":
                    clone.artifact_id = None
                elif case_kind == "empty_path":
                    art = session.get(Artifact, clone.artifact_id)
                    assert art is not None
                    art.relative_path = ""
                session.flush()
                preview = preview_audio_version_undo(session, run.id)
                assert preview["blocked_reason"] == "The baseline audio is no longer available."
                assert preview["restore_count"] == 0
        finally:
            env_undo["database"].dispose()


def test_f9_applied_false_preserves_applied_take_revision_and_undo_succeeds(
    tmp_path: Path,
) -> None:
    env = _seed_recast_fixture(tmp_path, segment_count=2)
    try:
        s0 = env["segment_ids"][0]
        with env["database"].immediate_session() as session:
            run = session.get(GenerationRun, env["run_id"])
            assert run is not None
            initialize_audio_version(session, run, env["baseline_take_ids"], [s0], [])
            first_applied = _create_take(session, env, s0, applied=True, suffix="-first")
            assert first_applied.revision == 1
            record_audio_version_take(session, run.id, first_applied, applied=True)

            # Later applied=False take with a distinct revision=9 must not overwrite
            # applied_take_id or applied_take_revision.
            later_take = _create_take(session, env, s0, applied=False, suffix="-later")
            later_take.revision = 9
            session.flush()
            record_audio_version_take(session, run.id, later_take, applied=False)

            seg_table = generation_audio_version_segments_table
            row = session.execute(
                select(
                    seg_table.c.generated_take_id,
                    seg_table.c.applied_take_id,
                    seg_table.c.applied_take_revision,
                ).where(seg_table.c.run_id == run.id, seg_table.c.segment_id == s0)
            ).one()
            assert row == (later_take.id, first_applied.id, 1)

            run.status = "completed"
            session.get(Job, env["job_id"]).status = "succeeded"
            session.flush()
            preview = preview_audio_version_undo(session, run.id)
            assert preview["blocked_reason"] is None and preview["restore_count"] == 1
    finally:
        env["database"].dispose()


def test_f2_f5_f6_strict_manifest_validation_selectors_atomicity_and_fail_closed_readers(
    tmp_path: Path,
) -> None:
    from pandrator.web.generation_segment_reads import GenerationSegmentReader
    from pandrator.web.workflow_handlers import WorkflowHandlers

    env = _seed_recast_fixture(tmp_path, segment_count=2)
    try:
        s0 = env["segment_ids"][0]
        with env["database"].immediate_session() as session:
            run = session.get(GenerationRun, env["run_id"])
            assert run is not None

            # F6: malformed selector raises before any clone or segment insert.
            with pytest.raises(KeyError):
                initialize_audio_version(
                    session, run, env["baseline_take_ids"], [s0], [{"key": "missing-label"}]
                )
            assert (
                session.scalars(
                    select(AudioTake.id).where(AudioTake.generation_run_id == run.id)
                ).all()
                == []
            )
            assert (
                session.scalars(
                    select(generation_audio_version_segments_table.c.segment_id).where(
                        generation_audio_version_segments_table.c.run_id == run.id
                    )
                ).all()
                == []
            )

            # F5: strict integer version validation rejects bool, float, and unhashable types.
            for bad_version in (True, False, 1.0, 2.0, "2", [], {"v": 2}):
                run.audio_version_json = {"version": bad_version, "kind": "recast"}
                run.has_audio_version = True
                assert is_recast_audio_version(run) is False
                with pytest.raises(
                    ValueError,
                    match="The selected generation run has an invalid audio-version selection.",
                ):
                    ensure_recast_audio_version(run)

            # Corrupt recast state: has_audio_version=True, audio_version_json=None.
            run.audio_version_json = None
            run.has_audio_version = True
            session.flush()

            # initialize_audio_version refuses already-flagged run.
            with pytest.raises(
                ValueError, match="Audio versions require a new standalone generation run."
            ):
                initialize_audio_version(session, run, env["baseline_take_ids"], [s0], [])

        # F2: all non-#169 readers fail closed instead of falling back to regular execution.
        handlers = WorkflowHandlers(env["database"], env["paths"])
        with pytest.raises(
            ValueError,
            match="The selected generation run has an invalid audio-version selection.",
        ):
            handlers.run_generation(
                {"generation_run_id": env["run_id"], "segment_ids": [s0], "operation": "regenerate"},
                lambda *_args: None,
                threading.Event(),
            )

        with pytest.raises(ValueError, match="The selected audio version is invalid."):
            get_generation_run_coverage(env["database"], env["run_id"], audio_version_side="after")

        reader = GenerationSegmentReader(env["database"], WorkspaceSettingsService(env["database"]))
        with pytest.raises(
            ValueError,
            match="The selected generation run has an invalid audio-version selection.",
        ):
            reader.list_segments(
                env["session_id"], generation_run_id=env["run_id"], audio_version_side="after"
            )

        with pytest.raises(
            ValueError,
            match="The selected generation run has an invalid audio-version selection.",
        ):
            finalize_generation_run(
                env["database"],
                run_id=env["run_id"],
                output_run_id=env["run_id"],
                plan_revision_id=env["revision_id"],
                operation="regenerate",
                repair_requested=False,
            )
    finally:
        env["database"].dispose()


def test_f3_f4_batched_history_summaries_and_page_scoped_segment_reads(tmp_path: Path) -> None:
    from pandrator.web.generation_history_reads import GenerationHistoryReader
    from pandrator.web.generation_segment_reads import GenerationSegmentReader

    env = _seed_recast_fixture(tmp_path, segment_count=25)
    try:
        # Create 5 v2 recast runs on the session.
        recast_ids: list[str] = []
        with env["database"].immediate_session() as session:
            for seq in range(5):
                if seq == 0:
                    run = session.get(GenerationRun, env["run_id"])
                    assert run is not None
                else:
                    run = GenerationRun(
                        session_id=env["session_id"],
                        plan_revision_id=env["revision_id"],
                        sequence_number=seq + 2,
                        operation="regenerate",
                        status="running",
                        settings_snapshot_json={"tts": {"service": "openai_tts"}},
                    )
                    session.add(run)
                    session.flush()
                initialize_audio_version(
                    session,
                    run,
                    env["baseline_take_ids"],
                    env["segment_ids"][: seq + 2],
                    [{"key": f"speaker:s{seq}", "label": f"Speaker {seq}"}],
                )
                take = _create_take(
                    session, env, env["segment_ids"][0], run_id=run.id, applied=False, suffix=f"-h{seq}"
                )
                record_audio_version_take(session, run.id, take, applied=False)
                run.status = "completed"
                recast_ids.append(run.id)

        # F3: list_runs executes a single GROUP BY aggregate query across all 5 v2 recast runs.
        history = GenerationHistoryReader(env["database"])
        with _SqlRecorder(env["database"].engine) as rec:
            listed = history.list_runs(env["session_id"])
        av_queries = [
            stmt for stmt in rec.statements if "generation_audio_version_segments" in stmt.lower()
        ]
        assert len(av_queries) == 1
        assert "group by" in av_queries[0].lower()
        by_id = {item["id"]: item for item in listed}
        for seq, rid in enumerate(recast_ids):
            assert by_id[rid]["audio_version"]["target_count"] == seq + 2
            assert by_id[rid]["audio_version"]["generated_count"] == 1

        # F4: paginated list_segments scopes v2 take query to page segment IDs and skips empty pages.
        seg_reader = GenerationSegmentReader(
            env["database"], WorkspaceSettingsService(env["database"])
        )
        with _SqlRecorder(env["database"].engine) as rec_page:
            page = seg_reader.list_segments(
                env["session_id"],
                generation_run_id=recast_ids[0],
                audio_version_side="after",
                cursor=0,
                limit=5,
            )
        assert len(page["items"]) == 5
        page_av_queries = [
            stmt
            for stmt in rec_page.statements
            if "generation_audio_version_segments" in stmt.lower()
        ]
        assert len(page_av_queries) == 1
        assert "segment_id in" in page_av_queries[0].lower()

        with _SqlRecorder(env["database"].engine) as rec_empty:
            empty_page = seg_reader.list_segments(
                env["session_id"],
                generation_run_id=recast_ids[0],
                audio_version_side="after",
                cursor=100,
                limit=5,
            )
        assert empty_page["items"] == []
        assert not any(
            "generation_audio_version_segments" in stmt.lower() for stmt in rec_empty.statements
        )
    finally:
        env["database"].dispose()


def test_f10_detached_run_null_ordinal_parity_and_over_500_resume_chunking(
    tmp_path: Path,
) -> None:
    from pydub import AudioSegment

    from pandrator.web.generation_audio_identity import (
        IDENTITY_KEY,
        plan_audio_identities,
    )
    from pandrator.web.speech_plan_context import plan_signature
    from pandrator.web.tts_providers import TtsCapabilities
    from pandrator.web.workflow_handlers import WorkflowHandlers

    env = _seed_recast_fixture(tmp_path, segment_count=505)
    try:
        s0, s1, s2 = env["segment_ids"][:3]
        # 1. Detached v2 run raises RuntimeError without explicit session, works with session.
        with env["database"].immediate_session() as session:
            run = session.get(GenerationRun, env["run_id"])
            assert run is not None
            initialize_audio_version(
                session, run, env["baseline_take_ids"], env["segment_ids"], []
            )
            # Set two rows to target_ordinal=None to verify NULL-last ordering parity.
            seg_table = generation_audio_version_segments_table
            session.execute(
                seg_table.update()
                .where(seg_table.c.run_id == run.id, seg_table.c.segment_id.in_([s0, s1]))
                .values(target_ordinal=None)
            )
            ordered_targets = audio_version_target_segment_ids(run, session=session)
            assert ordered_targets is not None
            assert ordered_targets[-2:] == sorted([s0, s1])
            assert ordered_targets[0] == s2
            # Restore ordinal values before resume check.
            session.execute(
                seg_table.update()
                .where(seg_table.c.run_id == run.id, seg_table.c.segment_id == s0)
                .values(target_ordinal=0)
            )
            session.execute(
                seg_table.update()
                .where(seg_table.c.run_id == run.id, seg_table.c.segment_id == s1)
                .values(target_ordinal=1)
            )

        with env["database"].session() as session:
            detached = session.get(GenerationRun, env["run_id"])
            assert detached is not None
            _ = detached.audio_version_json
        with pytest.raises(RuntimeError, match="A database session is required"):
            audio_version_take_ids(detached, "before")
        with pytest.raises(RuntimeError, match="A database session is required"):
            audio_version_summary(detached)
        with env["database"].session() as session:
            assert len(audio_version_take_ids(detached, "before", session=session) or {}) == 505
            assert (audio_version_summary(detached, session=session) or {})["target_count"] == 505

        # 2. Seed 505 completed reusable takes and verify >500 resume chunking on v2 and v1.
        settings_service = WorkspaceSettingsService(env["database"])
        with env["database"].immediate_session() as session:
            resolved_settings, _ = settings_service.resolve_in_session(session, env["session_id"])
            identities = plan_audio_identities(session, env["revision_id"], resolved_settings)
            snapshot = {
                **resolved_settings,
                "speech_plan_signature": plan_signature(session, env["revision_id"]),
                "generation_audio_identities": identities,
            }
            run = session.get(GenerationRun, env["run_id"])
            assert run is not None
            run.settings_snapshot_json = snapshot
            run.status = "paused"
            session.get(Job, env["job_id"]).status = "running"

            art_owner = resolve_artifact_ownership(session, session_id=env["session_id"])
            art_rows: list[dict[str, Any]] = []
            take_rows: list[dict[str, Any]] = []
            generated_map: dict[str, str] = {}
            for idx, seg_id in enumerate(env["segment_ids"]):
                aid = new_id()
                tid = new_id()
                generated_map[seg_id] = tid
                art_rows.append(
                    {
                        "id": aid,
                        "workspace_id": art_owner.workspace_id,
                        "project_id": art_owner.project_id,
                        "session_id": env["session_id"],
                        "kind": "audio",
                        "role": "generation_take",
                        "relative_path": f"sessions/{env['session_id']}/audio/r505-{idx}.wav",
                        "mime_type": "audio/wav",
                        "size_bytes": 1644,
                        "content_hash": f"r505-hash-{idx}",
                        "state": "current",
                        "metadata_json": {IDENTITY_KEY: identities[seg_id]},
                    }
                )
                take_rows.append(
                    {
                        "id": tid,
                        "generation_segment_id": seg_id,
                        "generation_run_id": run.id,
                        "artifact_id": aid,
                        "status": "completed",
                        "is_active": False,
                        "kind": "tts",
                        "settings_hash": identities[seg_id]["settings_hash"],
                        "duration_ms": 1000,
                        "revision": 1,
                    }
                )
            for offset in range(0, len(art_rows), 500):
                session.execute(Artifact.__table__.insert(), art_rows[offset : offset + 500])
            for offset in range(0, len(take_rows), 500):
                session.execute(AudioTake.__table__.insert(), take_rows[offset : offset + 500])
            seg_table = generation_audio_version_segments_table
            for seg_id, tid in generated_map.items():
                session.execute(
                    seg_table.update()
                    .where(seg_table.c.run_id == run.id, seg_table.c.segment_id == seg_id)
                    .values(generated_take_id=tid)
                )

        handlers = WorkflowHandlers(env["database"], env["paths"])
        calls: list[str] = []

        def _synth(text: str, *_args: Any, **_kwargs: Any) -> AudioSegment:
            calls.append(text)
            return AudioSegment.silent(duration=40)

        payload = {
            "generation_run_id": env["run_id"],
            "segment_ids": env["segment_ids"],
            "operation": "resume",
        }
        with (
            patch.object(handlers.tts_providers, "synthesize", side_effect=_synth),
            patch.object(
                handlers.tts_providers,
                "synthesis_capabilities",
                return_value=TtsCapabilities(default_batch_size=1, max_batch_size=1),
            ),
        ):
            # v2 resume uses SQL subquery (single query, 0 synth calls).
            res_v2 = handlers.run_generation(payload, lambda *_args: None, threading.Event())
            assert res_v2["skipped"] == 505 and res_v2["generated"] == 0 and calls == []

            # Convert to legacy v1 and verify chunked IN (<=500) batches on resume.
            with env["database"].immediate_session() as session:
                run = session.get(GenerationRun, env["run_id"])
                assert run is not None
                before_map = audio_version_take_ids(run, "before", session=session) or {}
                run.audio_version_json = {
                    "version": 1,
                    "kind": "recast",
                    "selectors": [],
                    "target_segment_ids": list(env["segment_ids"]),
                    "before_take_ids": dict(before_map),
                    "after_take_ids": dict(generated_map),
                    "generated_take_ids": dict(generated_map),
                    "applied_take_ids": {},
                    "applied_take_revisions": {},
                    "undone": False,
                }
                session.execute(
                    generation_audio_version_segments_table.delete().where(
                        generation_audio_version_segments_table.c.run_id == run.id
                    )
                )
                run.status = "paused"

            in_batch_sizes: list[int] = []

            def _capture_batches(
                _conn: Any,
                _cursor: Any,
                statement: str,
                parameters: Any,
                _context: Any,
                _executemany: bool,
            ) -> None:
                if "audio_takes.id IN (" in statement:
                    in_batch_sizes.append(len(parameters))

            event.listen(env["database"].engine, "before_cursor_execute", _capture_batches)
            try:
                res_v1 = handlers.run_generation(payload, lambda *_args: None, threading.Event())
            finally:
                event.remove(env["database"].engine, "before_cursor_execute", _capture_batches)
            assert res_v1["skipped"] == 505 and res_v1["generated"] == 0 and calls == []
            assert in_batch_sizes and all(size <= 503 for size in in_batch_sizes)
            assert len(in_batch_sizes) == 2
    finally:
        env["database"].dispose()


def test_r10_legacy_v1_http_undo_routes_and_manual_override_blocking(
    recast_case: dict[str, Any],
) -> None:
    from uuid import uuid4

    from tests.test_generation_recast_routes import start

    case = recast_case
    database = case["services"]["database"]
    run_payload, _body, _key = start(case)
    run_id = run_payload["id"]

    # Convert started recast into pure legacy v1 (0 normalized rows), record an
    # applied take, and complete run + job.
    with database.immediate_session() as session:
        run = session.get(GenerationRun, run_id)
        assert run is not None
        targets = audio_version_target_segment_ids(run, session=session) or []
        before_map = audio_version_take_ids(run, "before", session=session) or {}
        run.audio_version_json = {
            "version": 1,
            "kind": "recast",
            "selectors": list((run.audio_version_json or {}).get("selectors") or []),
            "target_segment_ids": list(targets),
            "before_take_ids": dict(before_map),
            "after_take_ids": dict(before_map),
            "generated_take_ids": {},
            "applied_take_ids": {},
            "applied_take_revisions": {},
            "undone": False,
        }
        session.execute(
            generation_audio_version_segments_table.delete().where(
                generation_audio_version_segments_table.c.run_id == run.id
            )
        )
        seg_id = targets[0]
        original = session.scalar(
            select(AudioTake).where(
                AudioTake.generation_segment_id == seg_id, AudioTake.is_active.is_(True)
            )
        )
        assert original is not None
        original.is_active = False
        original.revision += 1
        replacement = AudioTake(
            generation_segment_id=seg_id,
            generation_run_id=run.id,
            artifact_id=original.artifact_id,
            status="completed",
            is_active=True,
        )
        session.add(replacement)
        session.flush()
        record_audio_version_take(session, run.id, replacement, applied=True)
        run.status = "completed"
        session.get(Job, run.job_id).status = "succeeded"
        replacement_id = replacement.id
        baseline_id = before_map[seg_id]

    undo_base = f"/api/v1/generation-runs/{run_id}/audio-version"
    preview_res = case["client"].post(
        undo_base + "/undo-preview", json={}, headers=case["headers"]
    )
    assert preview_res.status_code == 200, preview_res.json
    assert preview_res.json["restore_count"] == 1
    assert preview_res.json["blocked_reason"] is None
    initial_hash = preview_res.json["selection_hash"]

    # Manual re-selection of the same take via GenerationService.select_take blocks HTTP undo!
    with database.session() as session:
        seg_rev = plan_blocks.block_by_id(session, seg_id).revision
    case["services"]["generation"].select_take(seg_id, replacement_id, seg_rev)

    blocked_preview = case["client"].post(
        undo_base + "/undo-preview", json={}, headers=case["headers"]
    )
    assert blocked_preview.status_code == 200
    assert blocked_preview.json["restore_count"] == 0
    assert "manual choice" in blocked_preview.json["blocked_reason"]

    blocked_undo = case["client"].post(
        undo_base + "/undo",
        json={"expected_selection_hash": initial_hash},
        headers={**case["headers"], "Idempotency-Key": str(uuid4())},
    )
    assert blocked_undo.status_code == 409

    # Now verify successful HTTP undo on a clean legacy v1 run restores baseline and marks undone.
    # Reset replacement.revision back to the recorded v1 applied revision so undo is permitted.
    with database.immediate_session() as session:
        run = session.get(GenerationRun, run_id)
        assert run is not None and run.audio_version_json is not None
        recorded_rev = run.audio_version_json["applied_take_revisions"][seg_id]
        session.get(AudioTake, replacement_id).revision = recorded_rev

    fresh_preview = case["client"].post(
        undo_base + "/undo-preview", json={}, headers=case["headers"]
    )
    assert fresh_preview.status_code == 200 and fresh_preview.json["restore_count"] == 1
    undo_res = case["client"].post(
        undo_base + "/undo",
        json={"expected_selection_hash": fresh_preview.json["selection_hash"]},
        headers={**case["headers"], "Idempotency-Key": str(uuid4())},
    )
    assert undo_res.status_code == 200, undo_res.json
    assert undo_res.json["restored_count"] == 1
    with database.session() as session:
        active = session.scalar(
            select(AudioTake).where(
                AudioTake.generation_segment_id == seg_id, AudioTake.is_active.is_(True)
            )
        )
        assert active is not None and active.id == baseline_id
        stored = session.get(GenerationRun, run_id)
        assert stored is not None and stored.audio_version_json is not None
        assert stored.audio_version_json["version"] == 1
        assert stored.audio_version_json["undone"] is True

