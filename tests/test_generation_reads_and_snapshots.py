"""Regression suite for Story 8.2: generation reads, estimates, scheduling, and snapshot avoidance.

Covers R4 (partial boundary-flag index), R5 (subquery-free pause successors),
R6 (Unicode-safe SQL search pre-filtering and page-scoped voice references),
R7 (promoted GenerationRun summary columns, deferred blobs, Story 8.3
``has_audio_version`` handoff), and Alembic revision ``0096`` roundtrips.
No wall-clock timing assertions are used.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import uuid
import wave
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import event, select
from sqlalchemy.orm import defer

from pandrator.runtime import DataPaths
from pandrator.web import generation_audio_versions, generation_search, plan_blocks
from pandrator.web.artifacts import ArtifactService
from pandrator.web.comparison_exports import (
    prepare_comparison_export,
    revalidate_comparison_export_in_session,
)
from pandrator.web.database import SCHEMA_HEAD, Database, sqlite_url, upgrade_database
from pandrator.web.generation_estimates import plan_time_estimate
from pandrator.web.generation_scheduling import (
    canonical_regeneration_root,
    enqueue_generation_resume,
    interrupted_run_id,
    regeneration_baton_descendants,
    release_interrupted_run,
    resume_segment_ids,
)
from pandrator.web.generation_search import literal_matches
from pandrator.web.generation_segment_reads import GenerationSegmentReader
from pandrator.web.jobs import JobQueue
from pandrator.web.models import (
    AudioTake,
    GenerationPlan,
    GenerationRun,
    GenerationSegment,
    Job,
    OutputAssembly,
    SessionRecord,
    generation_revision_blocks_table,
)
from pandrator.web.output_assembly_lifecycle import mark_output_assemblies_stale
from pandrator.web.project_segment_speech import SegmentSpeechReferenceIndex
from pandrator.web.project_speech_references import put_project_speech_reference
from pandrator.web.projects.models import Project
from pandrator.web.sessions import SessionService
from pandrator.web.settings_policy import stable_hash
from pandrator.web.workflow_generation_publication import (
    GenerationTakePublication,
    publish_generation_take,
)
from pandrator.web.workspace import GenerationService, WorkspaceSettingsService

MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "pandrator/web/migrations"
MIGRATION_0096_PATH = MIGRATIONS_DIR / "versions/0096_generation_read_summary_columns.py"


def _alembic_config(db_path: Path) -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR).replace("%", "%%"))
    config.set_main_option("sqlalchemy.url", sqlite_url(db_path).replace("%", "%%"))
    return config


def _load_migration_0096():
    spec = importlib.util.spec_from_file_location("migration0096", MIGRATION_0096_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _bootstrap(
    tmp_path: Path,
    *,
    workflow_kind: str = "audiobook",
    segments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    paths = DataPaths.from_value(tmp_path / "data").ensure()
    upgrade_database(paths.database)
    database = Database(paths.database)
    settings = WorkspaceSettingsService(database)
    jobs = JobQueue(database)
    artifacts = ArtifactService(database, paths)
    generation = GenerationService(database, jobs, settings, artifacts=artifacts)
    reader = GenerationSegmentReader(database, settings)
    record = SessionService(database).create("Story 8.2 test", workflow_kind=workflow_kind)
    plan = generation.create_plan(
        record.id,
        source_revision_id=None,
        settings={},
        segments=segments
        if segments is not None
        else [{"text": f"Block {i} content."} for i in range(10)],
    )
    with database.session() as session:
        session_row = session.get(SessionRecord, record.id)
        assert session_row is not None
        project = session.get(Project, session_row.project_id)
        assert project is not None
        workspace_id = project.workspace_id
        project_id = project.id
        plan_row = session.scalar(
            select(GenerationPlan).where(GenerationPlan.session_id == record.id)
        )
        assert plan_row is not None
        plan_id = plan_row.id
        seg_ids = list(
            session.scalars(
                select(GenerationSegment.id)
                .where(GenerationSegment.plan_revision_id == plan["active_revision_id"])
                .order_by(GenerationSegment.ordinal)
            ).all()
        )
    return {
        "paths": paths,
        "database": database,
        "settings": settings,
        "jobs": jobs,
        "artifacts": artifacts,
        "generation": generation,
        "reader": reader,
        "session_id": record.id,
        "project_id": project_id,
        "workspace_id": workspace_id,
        "plan_id": plan_id,
        "revision_id": plan["active_revision_id"],
        "segment_ids": seg_ids,
    }


def _make_wav(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(b"\x00\x00" * 1600)
    return path


def _capture_sql(engine: Any) -> tuple[list[str], Any]:
    statements: list[str] = []

    def _on_execute(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        statements.append(" ".join(statement.split()))

    event.listen(engine, "before_cursor_execute", _on_execute)
    return statements, _on_execute


def _capture_sql_with_params(engine: Any) -> tuple[list[tuple[str, Any]], Any]:
    statements: list[tuple[str, Any]] = []

    def _on_execute(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_args: Any) -> None:
        statements.append((" ".join(statement.split()), parameters))

    event.listen(engine, "before_cursor_execute", _on_execute)
    return statements, _on_execute


def _explain_plan(db_path: Path, statement: str, parameters: Any) -> str:
    with closing(sqlite3.connect(db_path)) as conn:
        rows = conn.execute(f"EXPLAIN QUERY PLAN {statement}", parameters).fetchall()
    return " ".join(str(row[3]) for row in rows)


# ---------------------------------------------------------------------------
# R4: Partial boundary-flag index & filtering parity
# ---------------------------------------------------------------------------


def test_r4_boundary_flag_count_filter_and_query_plan(tmp_path: Path) -> None:
    segments = [
        {"text": "Clean 0", "speech_block_provenance": {}},
        {"text": "Flagged string 1", "speech_block_provenance": {"risk_flags": ["long"]}},
        {
            "text": "Flagged dict 2",
            "speech_block_provenance": {"risk_flags": [{"kind": "overlap"}]},
        },
        {"text": "Empty array 3", "speech_block_provenance": {"risk_flags": []}},
        {"text": "Null flags 4", "speech_block_provenance": {"risk_flags": None}},
        {"text": "Non-array str 5", "speech_block_provenance": {"risk_flags": "bad"}},
        {"text": "Non-array int 6", "speech_block_provenance": {"risk_flags": 42}},
        {"text": "Non-array obj 7", "speech_block_provenance": {"risk_flags": {"a": 1}}},
        {"text": "Removed flagged 8", "speech_block_provenance": {"risk_flags": ["removed"]}},
    ]
    env = _bootstrap(tmp_path, segments=segments)
    database: Database = env["database"]
    reader: GenerationSegmentReader = env["reader"]
    try:
        # Mark segment 8 as removed.
        with database.immediate_session() as session:
            session.execute(
                generation_revision_blocks_table.update()
                .where(
                    generation_revision_blocks_table.c.revision_id == env["revision_id"],
                    generation_revision_blocks_table.c.block_id == env["segment_ids"][8],
                )
                .values(removed=True)
            )

        captured_full, listener = _capture_sql_with_params(database.engine)
        try:
            full = reader.list_segments(env["session_id"], limit=50, view="compact")
        finally:
            event.remove(database.engine, "before_cursor_execute", listener)
        assert full["boundary_flag_count"] == 2
        assert full["total"] == 9

        captured_true, listener = _capture_sql_with_params(database.engine)
        try:
            flagged = reader.list_segments(
                env["session_id"], limit=50, view="compact", boundary_flags=True
            )
        finally:
            event.remove(database.engine, "before_cursor_execute", listener)
        assert flagged["boundary_flag_count"] == 2
        assert flagged["total"] == 2
        assert [item["id"] for item in flagged["items"]] == [
            env["segment_ids"][1],
            env["segment_ids"][2],
        ]

        captured_false, listener = _capture_sql_with_params(database.engine)
        try:
            unflagged = reader.list_segments(
                env["session_id"], limit=50, view="compact", boundary_flags=False
            )
        finally:
            event.remove(database.engine, "before_cursor_execute", listener)
        assert unflagged["boundary_flag_count"] == 2
        assert unflagged["total"] == 6  # 9 total - 2 flagged - 1 removed
        assert env["segment_ids"][8] not in [item["id"] for item in unflagged["items"]]
        assert env["segment_ids"][1] not in [item["id"] for item in unflagged["items"]]
        assert env["segment_ids"][5] in [item["id"] for item in unflagged["items"]]

        # Verify EXPLAIN QUERY PLAN on the ACTUAL emitted SQL statements + bound params.
        count_stmts = [
            (sql, params)
            for sql, params in captured_full
            if "json_type(" in sql.lower() and "count(" in sql.lower()
        ]
        assert len(count_stmts) == 1
        true_page_stmts = [
            (sql, params)
            for sql, params in captured_true
            if "json_type(" in sql.lower()
            and "count(" not in sql.lower()
            and "not in" not in sql.lower()
        ]
        assert len(true_page_stmts) == 1
        false_page_stmts = [
            (sql, params)
            for sql, params in captured_false
            if "json_type(" in sql.lower()
            and "count(" not in sql.lower()
            and "not in" in sql.lower()
        ]
        assert len(false_page_stmts) == 1

        for label, (sql, params) in (
            ("boundary_flag_count", count_stmts[0]),
            ("boundary_flags=True", true_page_stmts[0]),
            ("boundary_flags=False", false_page_stmts[0]),
        ):
            plan_text = _explain_plan(env["paths"].database, sql, params)
            assert "ix_generation_segments_plan_boundary_flags" in plan_text, (
                f"{label} emitted SQL {sql!r} plan was: {plan_text}"
            )

        # Also check 0-flagged audiobook revision.
        env_zero = _bootstrap(tmp_path / "zero", segments=[{"text": f"Clean {i}"} for i in range(5)])
        try:
            res_zero = env_zero["reader"].list_segments(env_zero["session_id"], view="compact")
            assert res_zero["boundary_flag_count"] == 0
            assert (
                env_zero["reader"].list_segments(
                    env_zero["session_id"], view="compact", boundary_flags=True
                )["total"]
                == 0
            )
            assert (
                env_zero["reader"].list_segments(
                    env_zero["session_id"], view="compact", boundary_flags=False
                )["total"]
                == 5
            )
        finally:
            env_zero["database"].dispose()
    finally:
        database.dispose()


# ---------------------------------------------------------------------------
# R5: Subquery-free pause successor resolution
# ---------------------------------------------------------------------------


def test_r5_pause_successors_unfiltered_filtered_and_query_bounds(tmp_path: Path) -> None:
    # Build 12 blocks with alternating voices so voice-change pauses trigger.
    segments = [
        {"text": f"Sentence {i}.", "voice": "voice_a" if i % 2 == 0 else "voice_b"}
        for i in range(12)
    ]
    env = _bootstrap(tmp_path, segments=segments)
    database: Database = env["database"]
    reader: GenerationSegmentReader = env["reader"]
    settings: WorkspaceSettingsService = env["settings"]
    try:
        # Remove blocks 4 and 5 to create an interior removed gap.
        with database.immediate_session() as session:
            session.execute(
                generation_revision_blocks_table.update()
                .where(
                    generation_revision_blocks_table.c.revision_id == env["revision_id"],
                    generation_revision_blocks_table.c.block_id.in_(
                        [env["segment_ids"][4], env["segment_ids"][5]]
                    ),
                )
                .values(removed=True)
            )

        # 1. voice_change_silence_ms == 0 -> 0 successor queries, 0 scalar MIN subqueries.
        audio_state = settings.get(env["session_id"], "audio")
        audio_state = settings.update(
            env["session_id"],
            "audio",
            int(audio_state["revision"]),
            {**(audio_state.get("override") or {}), "voice_change_silence_ms": 0},
        )
        stmts, listener = _capture_sql(database.engine)
        try:
            res_zero = reader.list_segments(
                env["session_id"],
                cursor=0,
                limit=4,
                fields=["id", "ordinal", "assembly_silence_after_ms"],
                take_history="selected",
            )
        finally:
            event.remove(database.engine, "before_cursor_execute", listener)
        assert len(res_zero["items"]) == 4
        assert not any("select min(" in s.lower() for s in stmts)
        assert not any("ordinal > ?" in s.lower() for s in stmts)

        # 2. voice_change_silence_ms = 1200 -> compare unfiltered lookahead, removed lookahead,
        #    end_ordinal window, revision tail, and filtered interior gaps.
        settings.update(
            env["session_id"],
            "audio",
            int(audio_state["revision"]),
            {**(audio_state.get("override") or {}), "voice_change_silence_ms": 1200},
        )

        # Ground truth from full single page.
        full_pauses = {
            item["id"]: item["assembly_silence_after_ms"]
            for item in reader.list_segments(
                env["session_id"],
                cursor=0,
                limit=50,
                fields=["id", "ordinal", "assembly_silence_after_ms"],
                take_history="selected",
            )["items"]
        }

        # 2a. Unfiltered with active lookahead (cursor=0, limit=3 -> lookahead ordinal=3 active).
        stmts, listener = _capture_sql(database.engine)
        try:
            page_active_la = reader.list_segments(
                env["session_id"],
                cursor=0,
                limit=3,
                fields=["id", "ordinal", "assembly_silence_after_ms"],
                take_history="selected",
            )
        finally:
            event.remove(database.engine, "before_cursor_execute", listener)
        assert not any("select min(" in s.lower() for s in stmts)
        assert not any("ordinal > ?" in s.lower() for s in stmts)  # reused lookahead!
        for item in page_active_la["items"]:
            assert item["assembly_silence_after_ms"] == full_pauses[item["id"]]

        # 2b. Unfiltered with removed lookahead (cursor=0, limit=4 -> lookahead ordinal=4 removed!).
        #     Tail ordinal=3 (voice_b) must see next active ordinal=6 (voice_a) -> voice change!
        stmts, listener = _capture_sql(database.engine)
        try:
            page_removed_la = reader.list_segments(
                env["session_id"],
                cursor=0,
                limit=4,
                fields=["id", "ordinal", "assembly_silence_after_ms"],
                take_history="selected",
            )
        finally:
            event.remove(database.engine, "before_cursor_execute", listener)
        assert not any("select min(" in s.lower() for s in stmts)
        succ_queries = [s for s in stmts if "ordinal > ?" in s.lower()]
        assert len(succ_queries) == 1
        assert " limit " in succ_queries[0].lower()
        for item in page_removed_la["items"]:
            assert item["assembly_silence_after_ms"] == full_pauses[item["id"]]

        # 2b-ii. Unfiltered with explicit end_ordinal window (has_more=False, end_ordinal set):
        #        must still resolve tail successor after ordinal=2 (ordinal=3).
        stmts, listener = _capture_sql(database.engine)
        try:
            page_window = reader.list_segments(
                env["session_id"],
                cursor=0,
                end_ordinal=2,
                limit=10,
                fields=["id", "ordinal", "assembly_silence_after_ms"],
                take_history="selected",
            )
        finally:
            event.remove(database.engine, "before_cursor_execute", listener)
        assert not any("select min(" in s.lower() for s in stmts)
        assert len([s for s in stmts if "ordinal > ?" in s.lower()]) == 1
        for item in page_window["items"]:
            assert item["assembly_silence_after_ms"] == full_pauses[item["id"]]

        # 2b-iii. Unfiltered revision tail (has_more=False, end_ordinal=None):
        #         skips tail_successor query completely!
        stmts, listener = _capture_sql(database.engine)
        try:
            page_tail = reader.list_segments(
                env["session_id"],
                cursor=9,
                limit=10,
                fields=["id", "ordinal", "assembly_silence_after_ms"],
                take_history="selected",
            )
        finally:
            event.remove(database.engine, "before_cursor_execute", listener)
        assert not any("select min(" in s.lower() for s in stmts)
        assert not any("ordinal > ?" in s.lower() for s in stmts)
        for item in page_tail["items"]:
            assert item["assembly_silence_after_ms"] == full_pauses[item["id"]]

        # 2c. Filtered page with multiple interior gaps (ordinals 0, 3, 7, 10):
        #     capture actual (sql, params) and verify EXPLAIN QUERY PLAN on emitted CTE SQL.
        gapped_ids = [env["segment_ids"][i] for i in (0, 3, 7, 10)]
        captured_gapped, listener = _capture_sql_with_params(database.engine)
        try:
            page_gapped = reader.list_segments(
                env["session_id"],
                segment_ids=gapped_ids,
                fields=["id", "ordinal", "assembly_silence_after_ms"],
                take_history="selected",
            )
        finally:
            event.remove(database.engine, "before_cursor_execute", listener)
        gapped_sqls = [sql for sql, _ in captured_gapped]
        assert not any("select min(" in s.lower() for s in gapped_sqls)
        cte_stmts = [
            (sql, params)
            for sql, params in captured_gapped
            if "active_next_ordinals" in sql.lower()
        ]
        assert len(cte_stmts) == 1
        assert "ordinal <=" in cte_stmts[0][0].lower()
        plan_text = _explain_plan(env["paths"].database, cte_stmts[0][0], cte_stmts[0][1])
        assert "ix_generation_revision_blocks_rev_removed_ordinal" in plan_text, plan_text
        # The successor fetch touching both tables must be bounded with LIMIT.
        succ_fetch = [
            s.lower()
            for s in gapped_sqls
            if "generation_revision_blocks" in s.lower()
            and "generation_segments" in s.lower()
            and "ordinal in" in s.lower()
        ]
        assert len(succ_fetch) == 1 and " limit " in succ_fetch[0]
        for item in page_gapped["items"]:
            assert item["assembly_silence_after_ms"] == full_pauses[item["id"]]

        # 2c-ii. Filtered contiguous page (len(gap_ordinals) == 1):
        #        uses single LIMIT 1 tail successor query, not LEAD CTE.
        stmts, listener = _capture_sql(database.engine)
        try:
            page_single_gap = reader.list_segments(
                env["session_id"],
                segment_ids=[env["segment_ids"][0], env["segment_ids"][1]],
                fields=["id", "ordinal", "assembly_silence_after_ms"],
                take_history="selected",
            )
        finally:
            event.remove(database.engine, "before_cursor_execute", listener)
        assert not any("active_next_ordinals" in s.lower() for s in stmts)
        assert len([s for s in stmts if "ordinal > ?" in s.lower()]) == 1
        for item in page_single_gap["items"]:
            assert item["assembly_silence_after_ms"] == full_pauses[item["id"]]

        # 2d. All-removed page (with and without selected_run) emits 0 successor queries
        #     and never decodes selected_run.settings_snapshot_json!
        with database.immediate_session() as session:
            sel_run = GenerationRun(
                session_id=env["session_id"],
                plan_revision_id=env["revision_id"],
                sequence_number=1,
                operation="generate",
                status="completed",
                settings_snapshot_json={"tts": {"service": "openai_tts"}},
            )
            session.add(sel_run)
            session.flush()
            sel_run_id = sel_run.id
        with closing(sqlite3.connect(env["paths"].database)) as conn:
            conn.execute(
                "UPDATE generation_runs SET settings_snapshot_json = '{poison' WHERE id = ?",
                (sel_run_id,),
            )
            conn.commit()
        stmts, listener = _capture_sql(database.engine)
        try:
            page_removed = reader.list_segments(
                env["session_id"],
                generation_run_id=sel_run_id,
                segment_ids=[env["segment_ids"][4], env["segment_ids"][5]],
                fields=["id", "ordinal", "assembly_silence_after_ms"],
                take_history="selected",
            )
        finally:
            event.remove(database.engine, "before_cursor_execute", listener)
        assert not any("active_next_ordinals" in s.lower() for s in stmts)
        assert not any("ordinal > ?" in s.lower() for s in stmts)
        assert not any("settings_snapshot_json" in s.lower() for s in stmts)
        assert len(page_removed["items"]) == 2
    finally:
        database.dispose()


# ---------------------------------------------------------------------------
# R6: Unicode-safe SQL search pre-filter + page-scoped saved voice references
# ---------------------------------------------------------------------------


def test_r6_search_sql_prefilter_unicode_parity_and_short_circuit(tmp_path: Path) -> None:
    corpus = [
        {"text": "Die Straße ist lang.", "optimized_text": "Die STRASSE ist kurz."},
        {"text": "STRASSE in Berlin."},
        {"text": "sß edge case and ss here."},
        {"text": "Visit CAFÉ downtown and café au lait."},
        {"text": "İstanbul is historic; I\u0307stanbul and i\u0307stanbul too."},
        {"text": "Long ſtep with \u017f and Kelvin \u212a."},
        {"text": "Typographic \ufb01nd and \ufb03ce ligatures."},
        {"text": "Wildcards 100%_done\\path [x] literal."},
        {"text": "Emoji party 🎉🚀 celebration!"},
        {"text": "Completely unrelated filler text alpha beta gamma."},
        {"text": "Another filler line without target tokens."},
    ]
    env = _bootstrap(tmp_path, segments=corpus)
    database: Database = env["database"]
    reader: GenerationSegmentReader = env["reader"]
    try:
        queries = [
            "Straße",
            "STRASSE",
            "ss",
            "ß",
            "CAFÉ",
            "café",
            "İstanbul",
            "i\u0307",
            "ſ",
            "step",
            "K",
            "k",
            "ﬁ",
            "fi",
            "ffi",
            "100%_done\\path",
            "[x]",
            "🎉",
            "celebration",
            "kurz",
        ]
        for query in queries:
            for match_case in (False, True):
                for whole_word in (False, True):
                    for text_field in ("text", "spoken"):
                        result = reader.list_segments(
                            env["session_id"],
                            limit=50,
                            q=query,
                            match_case=match_case,
                            whole_word=whole_word,
                            text_field=text_field,
                            view="full",
                            take_history="selected",
                        )
                        expected: list[tuple[str, list[dict[str, int]]]] = []
                        for seg_id, row in zip(env["segment_ids"], corpus, strict=True):
                            source_text = (
                                row.get("optimized_text")
                                if text_field == "spoken" and row.get("optimized_text")
                                else row["text"]
                            ) or ""
                            matches = literal_matches(
                                source_text,
                                query,
                                match_case=match_case,
                                whole_word=whole_word,
                            )
                            if matches:
                                expected.append((seg_id, matches))
                        actual = [
                            (item["id"], item["search_matches"]) for item in result["items"]
                        ]
                        assert actual == expected, (
                            f"Mismatch for q={query!r}, match_case={match_case}, "
                            f"whole_word={whole_word}, text_field={text_field}"
                        )
                        assert result["total"] == len(expected)

        # Confirm SQL pre-filter passes only candidate rows to literal_matches (not all 11 rows).
        called_texts: list[str] = []
        original_lm = generation_search.literal_matches

        def _spy_lm(val: str, *args: Any, **kwargs: Any):
            called_texts.append(val)
            return original_lm(val, *args, **kwargs)

        with mock.patch.object(generation_search, "literal_matches", _spy_lm):
            res = reader.list_segments(
                env["session_id"], limit=50, q="celebration", view="compact"
            )
        assert res["total"] == 1
        assert len(called_texts) == 1

        # Confirm 0-match query skips page/total json_each('[]') queries completely.
        stmts, listener = _capture_sql(database.engine)
        try:
            miss = reader.list_segments(
                env["session_id"], limit=50, q="__no_such_token_xyz__", view="compact"
            )
        finally:
            event.remove(database.engine, "before_cursor_execute", listener)
        assert miss["total"] == 0
        assert miss["items"] == []
        assert not any("json_each(" in s.lower() for s in stmts)

        # Validation errors still raise ValueError.
        with pytest.raises(ValueError, match="4000"):
            reader.list_segments(env["session_id"], q="a" * 4001)
        with pytest.raises(ValueError, match="text_field"):
            reader.list_segments(env["session_id"], q="a", text_field="invalid")
    finally:
        database.dispose()


def test_r6_page_scoped_saved_voice_references(tmp_path: Path) -> None:
    env = _bootstrap(tmp_path, segments=[{"text": f"Line {i}"} for i in range(6)])
    database: Database = env["database"]
    reader: GenerationSegmentReader = env["reader"]
    settings: WorkspaceSettingsService = env["settings"]
    try:
        # Configure session to use audio_cpp so segment speech references are active.
        tts_state = settings.get(env["session_id"], "tts")
        settings.update(
            env["session_id"],
            "tts",
            int(tts_state["revision"]),
            {
                **(tts_state.get("override") or {}),
                "service": "audio_cpp",
                "model": "qwen3-tts-0.6b-base",
                "voice_mode_version": 0,
                "casting_enabled": False,
            },
        )

        # Mark segment 1 as removed; attach saved references to active seg 0, removed seg 1, and off-page seg 5.
        with database.immediate_session() as session:
            session.execute(
                generation_revision_blocks_table.update()
                .where(
                    generation_revision_blocks_table.c.revision_id == env["revision_id"],
                    generation_revision_blocks_table.c.block_id == env["segment_ids"][1],
                )
                .values(removed=True)
            )
            for idx in (0, 1, 5):
                seg_id = env["segment_ids"][idx]
                put_project_speech_reference(
                    session,
                    env["session_id"],
                    f"segment:{seg_id}",
                    selector={"voice": f"speaker-{idx}"},
                    binding={
                        "adapter": "audio_cpp",
                        "model": "qwen3-tts-0.6b-base",
                        "voice": f"speaker-{idx}",
                        "display_name": f"Speaker {idx}",
                    },
                    pin=None,
                    expected_revision=0,
                    authorization_guard=lambda _s: None,
                )

        # Unit check SegmentSpeechReferenceIndex.for_segments() directly:
        with database.session() as session:
            idx_cache = SegmentSpeechReferenceIndex(session)
            stmts, listener = _capture_sql(database.engine)
            try:
                # Empty and non-UUID legacy IDs emit 0 queries and never raise ValueError.
                assert idx_cache.for_segments(env["session_id"], []) == {}
                assert idx_cache.for_segments(env["session_id"], ["legacy-non-uuid", ""]) == {}
                assert stmts == []

                # Active + removed + non-UUID in 1 PK query (no join to generation_segments).
                found = idx_cache.for_segments(
                    env["session_id"],
                    [env["segment_ids"][0], env["segment_ids"][1], "legacy-id"],
                )
                assert set(found) == {
                    f"segment:{env['segment_ids'][0]}",
                    f"segment:{env['segment_ids'][1]}",
                }
                ref_queries = [s for s in stmts if "project_speech_references" in s.lower()]
                assert len(ref_queries) == 1
                assert "generation_segments" not in ref_queries[0].lower()
                assert "slot_key in" in ref_queries[0].lower()

                # Second call for same segments hits memoization with 0 extra queries.
                stmts.clear()
                found_again = idx_cache.for_segments(
                    env["session_id"], [env["segment_ids"][0], env["segment_ids"][1]]
                )
                assert set(found_again) == set(found)
                assert stmts == []
            finally:
                event.remove(database.engine, "before_cursor_execute", listener)

        # End-to-end paginated list_segments (page of 2: seg 0 active + seg 1 removed).
        stmts, listener = _capture_sql(database.engine)
        try:
            page = reader.list_segments(
                env["session_id"], cursor=0, limit=2, view="full", take_history="selected"
            )
        finally:
            event.remove(database.engine, "before_cursor_execute", listener)
        ref_queries = [s for s in stmts if "project_speech_references" in s.lower()]
        assert len(ref_queries) == 1
        assert "generation_segments" not in ref_queries[0].lower()
        assert page["items"][0]["retained_voice"]["display_name"] == "Speaker 0"
        assert page["items"][1]["retained_voice"]["display_name"] == "Speaker 1"
    finally:
        database.dispose()


def test_r6_removed_segment_saved_reference_ignored_by_identity_and_performance_freeze(
    tmp_path: Path,
) -> None:
    from pandrator.web.generation_audio_identity import (
        IDENTITY_KEY,
        AudioIdentityContext,
        take_reuse_reason,
    )
    from pandrator.web.generation_performance_snapshot import (
        freeze_generation_performance_snapshot,
    )

    env = _bootstrap(tmp_path, segments=[{"text": "Active block"}, {"text": "Removed block"}])
    database: Database = env["database"]
    reader: GenerationSegmentReader = env["reader"]
    settings: WorkspaceSettingsService = env["settings"]
    try:
        tts_state = settings.get(env["session_id"], "tts")
        settings.update(
            env["session_id"],
            "tts",
            int(tts_state["revision"]),
            {
                **(tts_state.get("override") or {}),
                "service": "audio_cpp",
                "model": "qwen3-tts-0.6b-base",
                "voice_mode_version": 0,
                "casting_enabled": False,
            },
        )
        removed_id = env["segment_ids"][1]
        active_id = env["segment_ids"][0]
        snapshot, _ = settings.resolve(env["session_id"], sections=["tts", "audio"])

        with database.immediate_session() as session:
            session.execute(
                generation_revision_blocks_table.update()
                .where(
                    generation_revision_blocks_table.c.revision_id == env["revision_id"],
                    generation_revision_blocks_table.c.block_id == removed_id,
                )
                .values(removed=True)
            )
            # Attach a saved speech reference ONLY to the removed segment.
            put_project_speech_reference(
                session,
                env["session_id"],
                f"segment:{removed_id}",
                selector={"voice": "removed-custom-speaker"},
                binding={
                    "adapter": "audio_cpp",
                    "model": "qwen3-tts-0.6b-base",
                    "voice": "removed-custom-speaker",
                    "display_name": "Removed Speaker",
                },
                pin=None,
                expected_revision=0,
                authorization_guard=lambda _s: None,
            )

        # Register a completed take on the removed block using the base (unreferenced) identity.
        wav = _make_wav(env["paths"].uploads / "removed-take.wav")
        with database.session() as session:
            unbounded_ctx = AudioIdentityContext(session, snapshot)
            removed_row = session.scalar(
                select(GenerationSegment).where(
                    GenerationSegment.plan_revision_id == env["revision_id"],
                    GenerationSegment.id == removed_id,
                )
            )
            assert removed_row is not None
            unbounded_identity = unbounded_ctx.for_segment(removed_row)

        artifact = env["artifacts"].register(
            wav,
            kind="audio",
            role="generation_take",
            session_id=env["session_id"],
            metadata={IDENTITY_KEY: unbounded_identity},
        )
        with database.immediate_session() as session:
            seg = plan_blocks.block_by_id(session, removed_id)
            assert seg is not None
            seg.status = "completed"
            session.add(
                AudioTake(
                    generation_segment_id=removed_id,
                    artifact_id=artifact.id,
                    status="completed",
                    is_active=True,
                    duration_ms=100,
                )
            )

        # 1. list_segments() projects retained_voice for removed row, yet its reuse reason
        #    matches unbounded AudioIdentityContext (does NOT apply the saved reference).
        page = reader.list_segments(
            env["session_id"], cursor=0, limit=10, view="full", take_history="selected"
        )
        removed_item = next(item for item in page["items"] if item["id"] == removed_id)
        assert removed_item["retained_voice"]["display_name"] == "Removed Speaker"
        assert removed_item["audio_reuse_reason"] == "reusable"
        assert removed_item["has_reusable_take"] is True

        # 2. Direct bounded AudioIdentityContext matches unbounded even with shared ref index.
        with database.session() as session:
            shared_index = SegmentSpeechReferenceIndex(session)
            shared_index.for_segments(env["session_id"], [active_id, removed_id])
            bounded_ctx = AudioIdentityContext(
                session,
                snapshot,
                _segment_references=shared_index,
                _cast_segment_ids=[active_id, removed_id],
            )
            removed_row = session.scalar(
                select(GenerationSegment).where(
                    GenerationSegment.plan_revision_id == env["revision_id"],
                    GenerationSegment.id == removed_id,
                )
            )
            take_row = session.scalar(
                select(AudioTake).where(AudioTake.generation_segment_id == removed_id)
            )
            art_row = session.get(type(artifact), artifact.id)
            assert removed_row is not None and take_row is not None and art_row is not None
            assert bounded_ctx.for_segment(removed_row) == unbounded_identity
            assert (
                take_reuse_reason(removed_row, take_row, art_row, bounded_ctx.for_segment(removed_row))
                == "reusable"
            )

            # 3. freeze_generation_performance_snapshot with _freeze_segment_ids including
            #    the removed segment does NOT set has_block_voice / generation_control_snapshot.
            snap_copy = dict(snapshot)
            freeze_generation_performance_snapshot(
                session,
                env["revision_id"],
                snap_copy,
                _segment_reference_index=shared_index,
                _freeze_segment_ids=[active_id, removed_id],
            )
            assert "generation_control_snapshot" not in snap_copy
    finally:
        database.dispose()


def test_r7_uses_segment_speech_references_parity_including_custom_profile_fallthrough() -> None:
    from pandrator.web.generation_performance_snapshot import performance_runtime_settings
    from pandrator.web.generation_run_summary import extract_generation_run_summary
    from pandrator.web.project_segment_speech import uses_segment_speech_references

    cases = [
        {"tts": {"service": "audio_cpp", "voice_mode_version": 0}},
        {"tts": {"service": "audio_cpp", "voice_mode_version": 1, "casting_enabled": False}},
        {"tts": {"service": "audio_cpp", "voice_mode_version": 1, "casting_enabled": True}},
        {"tts": {"service": "openai_tts", "voice_mode_version": 0}},
        # Custom profile with unresolved endpoint falls through to preview_adapter / preview_service_id.
        {
            "tts": {
                "service": "custom",
                "preview_adapter": "audio_cpp",
                "voice_mode_version": 0,
            }
        },
        {
            "tts": {
                "service": "openai_compatible",
                "preview_service_id": "audio_cpp",
                "voice_mode_version": 0,
            }
        },
        {
            "tts": {
                "service": "custom",
                "preview_adapter": "openai",
                "voice_mode_version": 0,
            }
        },
        {
            "tts": {
                "service": "custom",
                "openai_audio_endpoint": "missing-endpoint",
                "preview_adapter": "audio_cpp",
                "voice_mode_version": 0,
            }
        },
        # Selected segment override switching service while strict single voice is off vs on.
        {
            "tts": {"service": "openai_tts", "voice_mode_version": 0},
            "selected_segment_override": {"tts": {"service": "audio_cpp"}},
        },
        {
            "tts": {"service": "openai_tts", "voice_mode_version": 1, "casting_enabled": False},
            "selected_segment_override": {"tts": {"service": "audio_cpp"}},
        },
    ]
    for snapshot in cases:
        expected = uses_segment_speech_references(performance_runtime_settings(snapshot))
        actual = extract_generation_run_summary(snapshot)["run_summary_json"][
            "uses_segment_speech_references"
        ]
        assert actual == expected, f"Parity mismatch for snapshot={snapshot!r}"


# ---------------------------------------------------------------------------
# R7: Promoted columns, deferred blobs, and Story 8.3 has_audio_version handoff
# ---------------------------------------------------------------------------


def test_r7_plan_time_estimate_reads_promoted_columns_without_decoding_snapshot(
    tmp_path: Path,
) -> None:
    env = _bootstrap(tmp_path, segments=[{"text": f"Line {i}"} for i in range(10)])
    database: Database = env["database"]
    try:
        base_time = datetime(2026, 5, 1, 10, 0, 0, tzinfo=timezone.utc)
        with database.immediate_session() as session:
            run = GenerationRun(
                session_id=env["session_id"],
                plan_revision_id=env["revision_id"],
                sequence_number=1,
                status="completed",
                settings_snapshot_json={
                    "tts": {
                        "service": "openai_tts",
                        "model": "gpt-4o-mini-tts",
                        "tts_concurrent_requests": 2,
                    }
                },
                created_at=base_time,
                updated_at=base_time,
            )
            # Also insert a run with tts_concurrent_requests=0 and non-dict tts to check edge parity.
            run_zero = GenerationRun(
                session_id=env["session_id"],
                plan_revision_id=env["revision_id"],
                sequence_number=2,
                status="completed",
                settings_snapshot_json={"tts": "not-a-dict"},
                created_at=base_time - timedelta(minutes=5),
                updated_at=base_time - timedelta(minutes=5),
            )
            session.add_all([run, run_zero])
            session.flush()
            run_id = run.id
            assert run.estimate_service == "openai_tts"
            assert run.estimate_model == "gpt-4o-mini-tts"
            assert run.estimate_concurrency == 2
            assert run_zero.estimate_concurrency == 1
            for idx, seg_id in enumerate(env["segment_ids"][:6]):
                session.add(
                    AudioTake(
                        generation_segment_id=seg_id,
                        generation_run_id=run_id,
                        status="completed",
                        duration_ms=1000,
                        created_at=base_time + timedelta(seconds=idx * 2),
                    )
                )

        # Poison raw settings_snapshot_json with invalid JSON after backfill:
        # any attempt to read/decode settings_snapshot_json will fail immediately.
        with closing(sqlite3.connect(env["paths"].database)) as conn:
            conn.execute(
                "UPDATE generation_runs SET settings_snapshot_json = '{not valid json' "
                "WHERE id = ?",
                (run_id,),
            )
            conn.commit()

        stmts, listener = _capture_sql(database.engine)
        try:
            with database.session() as session:
                est = plan_time_estimate(
                    session,
                    workspace_id=env["workspace_id"],
                    settings={
                        "tts": {
                            "service": "openai_tts",
                            "model": "GPT-4O-MINI-TTS",
                            "tts_concurrent_requests": "2",
                        }
                    },
                    blocks=100,
                )
                no_hist = plan_time_estimate(
                    session,
                    workspace_id=env["workspace_id"],
                    settings={"tts": {"service": "openai_tts", "model": "other"}},
                    blocks=100,
                )
                zero_blocks = plan_time_estimate(
                    session,
                    workspace_id=env["workspace_id"],
                    settings={"tts": {"service": "openai_tts", "model": "gpt-4o-mini-tts"}},
                    blocks=0,
                )
        finally:
            event.remove(database.engine, "before_cursor_execute", listener)

        assert est["estimated_seconds"] == 200.0
        assert run_id in est["estimate_basis"]
        assert no_hist == {"estimated_seconds": None, "estimate_basis": "no_history"}
        assert zero_blocks == {"estimated_seconds": None, "estimate_basis": "no_history"}
        assert not any("settings_snapshot_json" in s.lower() for s in stmts)
    finally:
        database.dispose()


def test_r7_scheduling_avoids_json_extract_and_blob_decodes_including_before_update(
    tmp_path: Path,
) -> None:
    env = _bootstrap(tmp_path, segments=[{"text": f"Block {i}"} for i in range(4)])
    database: Database = env["database"]
    jobs: JobQueue = env["jobs"]
    try:
        with database.immediate_session() as session:
            root = GenerationRun(
                session_id=env["session_id"],
                plan_revision_id=env["revision_id"],
                sequence_number=1,
                operation="generate",
                status="paused",
                pause_requested=True,
                settings_snapshot_json={
                    "tts": {"service": "openai_tts", "model": "m1"},
                    "generation_request_segment_ids": env["segment_ids"][:2],
                },
            )
            session.add(root)
            session.flush()
            child = GenerationRun(
                session_id=env["session_id"],
                plan_revision_id=env["revision_id"],
                source_generation_run_id=None,
                sequence_number=2,
                operation="regenerate",
                status="completed",
                resume_source_on_completion=True,
                settings_snapshot_json={
                    "tts": {"service": "openai_tts", "model": "m1"},
                    "interrupted_generation_run_id": root.id,
                },
            )
            sibling = GenerationRun(
                session_id=env["session_id"],
                plan_revision_id=env["revision_id"],
                source_generation_run_id=root.id,
                sequence_number=3,
                operation="regenerate",
                status="queued",
                resume_source_on_completion=False,
                settings_snapshot_json={
                    "tts": {"service": "openai_tts", "model": "m1"},
                    "interrupted_generation_run_id": root.id,
                },
            )
            session.add_all([child, sibling])
            session.flush()
            root_id, child_id, sibling_id = root.id, child.id, sibling.id

        # Poison settings_snapshot_json on ALL runs with invalid JSON so any decode crashes.
        with closing(sqlite3.connect(env["paths"].database)) as conn:
            conn.execute("UPDATE generation_runs SET settings_snapshot_json = '{poison'")
            conn.commit()

        stmts, listener = _capture_sql(database.engine)
        try:
            with database.immediate_session() as session:
                batons = regeneration_baton_descendants(session, root_id)
                assert [r.id for r in batons] == [child_id]

                child_row = session.get(
                    GenerationRun,
                    child_id,
                    options=[
                        defer(GenerationRun.settings_snapshot_json, raiseload=True),
                        defer(GenerationRun.audio_version_json, raiseload=True),
                    ],
                )
                assert child_row is not None
                assert interrupted_run_id(child_row) == root_id
                assert canonical_regeneration_root(
                    session, child_row, env["session_id"], env["revision_id"]
                ).id == child_id  # no source_generation_run_id

                # Release transfers baton to queued sibling (triggers before_update on both!).
                resumed = release_interrupted_run(session, jobs, child_row)
                assert resumed is None

            # Now mark sibling completed and release -> enqueues resume for root!
            with database.immediate_session() as session:
                sib_row = session.get(
                    GenerationRun,
                    sibling_id,
                    options=[
                        defer(GenerationRun.settings_snapshot_json, raiseload=True),
                        defer(GenerationRun.audio_version_json, raiseload=True),
                    ],
                )
                assert sib_row is not None
                assert sib_row.resume_source_on_completion is True
                sib_row.status = "completed"
                session.flush()
                resumed_job_id = release_interrupted_run(session, jobs, sib_row)
                assert resumed_job_id is not None
                resumed_job = session.get(Job, resumed_job_id)
                assert resumed_job is not None
                assert resumed_job.payload_json["segment_ids"] == env["segment_ids"][:2]
                assert f"session:{env['session_id']}" in (resumed_job.resource_keys_json or [])

                root_row = session.get(
                    GenerationRun,
                    root_id,
                    options=[
                        defer(GenerationRun.settings_snapshot_json, raiseload=True),
                        defer(GenerationRun.audio_version_json, raiseload=True),
                    ],
                )
                assert root_row is not None
                assert resume_segment_ids(session, root_row) == env["segment_ids"][:2]
                re_enqueued = enqueue_generation_resume(session, jobs, root_row)
                assert re_enqueued.payload_json["segment_ids"] == env["segment_ids"][:2]
        finally:
            event.remove(database.engine, "before_cursor_execute", listener)

        assert not any("json_extract(" in s.lower() for s in stmts)
        assert not any("settings_snapshot_json" in s.lower() for s in stmts)
        assert not any("audio_version_json" in s.lower() for s in stmts)

        # Cycle detection still raises ValueError.
        with database.immediate_session() as session:
            cyc_a = GenerationRun(
                session_id=env["session_id"],
                plan_revision_id=env["revision_id"],
                sequence_number=10,
                operation="regenerate",
                settings_snapshot_json={},
            )
            cyc_b = GenerationRun(
                session_id=env["session_id"],
                plan_revision_id=env["revision_id"],
                sequence_number=11,
                operation="regenerate",
                settings_snapshot_json={},
            )
            session.add_all([cyc_a, cyc_b])
            session.flush()
            cyc_a.source_generation_run_id = cyc_b.id
            cyc_b.source_generation_run_id = cyc_a.id
            session.flush()
            with pytest.raises(ValueError, match="cycle"):
                canonical_regeneration_root(
                    session, cyc_a, env["session_id"], env["revision_id"]
                )
    finally:
        database.dispose()


def test_r7_comparison_exports_and_narrow_segment_reads_avoid_snapshot_decodes(
    tmp_path: Path,
) -> None:
    env = _bootstrap(tmp_path, segments=[{"text": "Clip line 1"}, {"text": "Clip line 2"}])
    database: Database = env["database"]
    paths: DataPaths = env["paths"]
    reader: GenerationSegmentReader = env["reader"]
    try:
        wav = _make_wav(paths.uploads / "clip.wav")
        artifact = env["artifacts"].register(
            wav, kind="audio", role="generation_take", session_id=env["session_id"]
        )
        snapshot = {"tts": {"service": "openai_tts", "voice": "alloy"}, "audio": {"format": "wav"}}
        # Deliberately set legacy non-compact settings_hash != stable_hash(snapshot).
        legacy_non_compact_hash = "legacy-non-compact-hash-value"
        expected_snapshot_hash = stable_hash(snapshot)
        assert legacy_non_compact_hash != expected_snapshot_hash

        other_session = SessionService(database).create("Foreign session", workflow_kind="audiobook")
        other_plan = env["generation"].create_plan(
            other_session.id, source_revision_id=None, settings={}, segments=[{"text": "Other"}]
        )

        with database.immediate_session() as session:
            run = GenerationRun(
                session_id=env["session_id"],
                plan_revision_id=env["revision_id"],
                sequence_number=1,
                operation="generate",
                status="completed",
                settings_hash=legacy_non_compact_hash,
                settings_snapshot_json=snapshot,
            )
            bad_av_run = GenerationRun(
                session_id=env["session_id"],
                plan_revision_id=env["revision_id"],
                sequence_number=2,
                operation="regenerate",
                status="completed",
                settings_snapshot_json=snapshot,
                audio_version_json={"version": 99, "kind": "invalid"},
            )
            foreign_run = GenerationRun(
                session_id=other_session.id,
                plan_revision_id=other_plan["active_revision_id"],
                sequence_number=1,
                operation="generate",
                status="completed",
                settings_snapshot_json=snapshot,
            )
            session.add_all([run, bad_av_run, foreign_run])
            session.flush()
            run_id, bad_av_id, foreign_id = run.id, bad_av_run.id, foreign_run.id
            assert run.settings_snapshot_hash == expected_snapshot_hash
            assert bad_av_run.has_audio_version is True
            take = AudioTake(
                generation_segment_id=env["segment_ids"][0],
                generation_run_id=run_id,
                artifact_id=artifact.id,
                status="completed",
                is_active=True,
                duration_ms=100,
            )
            session.add(take)
            session.flush()
            take_id = take.id

        # Poison settings_snapshot_json on regular and foreign runs (and audio_version_json on regular).
        with closing(sqlite3.connect(paths.database)) as conn:
            conn.execute(
                "UPDATE generation_runs SET settings_snapshot_json = '{poison' "
                "WHERE id IN (?, ?)",
                (run_id, foreign_id),
            )
            conn.commit()

        # 1. Comparison export prepare + revalidate succeed with 0 settings_snapshot_json decodes.
        stmts, listener = _capture_sql(database.engine)
        try:
            prepared = prepare_comparison_export(
                database,
                paths,
                env["session_id"],
                {
                    "output_format": "wav",
                    "gap_ms": 0,
                    "clips": [
                        {
                            "generation_run_id": run_id,
                            "segment_id": env["segment_ids"][0],
                            "audio_version_side": "after",
                            "take_id": take_id,
                        }
                    ],
                },
            )
            with database.session() as session:
                revalidate_comparison_export_in_session(session, prepared)
        finally:
            event.remove(database.engine, "before_cursor_execute", listener)

        assert prepared.clips[0]["run_settings_hash"] == legacy_non_compact_hash
        assert prepared.clips[0]["run_settings_snapshot_hash"] == expected_snapshot_hash
        assert prepared.clips[0]["origin_run_settings_snapshot_hash"] == expected_snapshot_hash
        assert not any("settings_snapshot_json" in s.lower() for s in stmts)
        assert not any("audio_version_json" in s.lower() for s in stmts)

        # 2. Malformed non-null audio_version_json still fails validation.
        with pytest.raises(ValueError, match="invalid audio-version"):
            prepare_comparison_export(
                database,
                paths,
                env["session_id"],
                {
                    "output_format": "wav",
                    "gap_ms": 0,
                    "clips": [
                        {
                            "generation_run_id": bad_av_id,
                            "segment_id": env["segment_ids"][0],
                            "audio_version_side": "after",
                        }
                    ],
                },
            )

        # 3. Narrow list_segments with generation_run_id avoids decoding blobs; foreign run fails access first.
        stmts, listener = _capture_sql(database.engine)
        try:
            narrow = reader.list_segments(
                env["session_id"],
                generation_run_id=run_id,
                view="provenance",
                fields=["id", "ordinal", "status"],
                take_history="selected",
            )
            with pytest.raises(KeyError):
                reader.list_segments(
                    env["session_id"],
                    generation_run_id=foreign_id,
                    view="provenance",
                    fields=["id", "ordinal", "status"],
                )
        finally:
            event.remove(database.engine, "before_cursor_execute", listener)
        assert len(narrow["items"]) == 2
        assert not any("settings_snapshot_json" in s.lower() for s in stmts)
        assert not any("audio_version_json" in s.lower() for s in stmts)
    finally:
        database.dispose()


def test_r7_assembly_invalidation_publication_and_story_8_3_has_audio_version_handoff(
    tmp_path: Path,
) -> None:
    env = _bootstrap(tmp_path, segments=[{"text": "Take line 1"}])
    database: Database = env["database"]
    paths: DataPaths = env["paths"]
    try:
        with database.immediate_session() as session:
            regular_run = GenerationRun(
                session_id=env["session_id"],
                plan_revision_id=env["revision_id"],
                sequence_number=1,
                operation="generate",
                status="running",
                settings_snapshot_json={"tts": {"service": "openai_tts"}},
            )
            legacy_recast = GenerationRun(
                session_id=env["session_id"],
                plan_revision_id=env["revision_id"],
                sequence_number=2,
                operation="regenerate",
                status="completed",
                settings_snapshot_json={"tts": {"service": "openai_tts"}},
                audio_version_json={
                    "version": 1,
                    "kind": "recast",
                    "selectors": [],
                    "target_segment_ids": [env["segment_ids"][0]],
                    "before_take_ids": {},
                    "after_take_ids": {},
                    "generated_take_ids": {},
                    "applied_take_ids": {},
                    "applied_take_revisions": {},
                    "undone": False,
                },
            )
            # Story 8.3 normalized recast run: has_audio_version=True with audio_version_json=None!
            normalized_recast = GenerationRun(
                session_id=env["session_id"],
                plan_revision_id=env["revision_id"],
                sequence_number=3,
                operation="regenerate",
                status="running",
                settings_snapshot_json={"tts": {"service": "openai_tts"}},
                audio_version_json=None,
                has_audio_version=True,
            )
            # Non-recast run that will have legacy JSON text 'null' in audio_version_json.
            json_null_run = GenerationRun(
                session_id=env["session_id"],
                plan_revision_id=env["revision_id"],
                sequence_number=4,
                operation="generate",
                status="completed",
                settings_snapshot_json={"tts": {"service": "openai_tts"}},
                audio_version_json=None,
            )
            session.add_all([regular_run, legacy_recast, normalized_recast, json_null_run])
            session.flush()
            assert regular_run.has_audio_version is False
            assert legacy_recast.has_audio_version is True
            assert normalized_recast.has_audio_version is True
            assert json_null_run.has_audio_version is False

            # Verify updating unrelated field or setting audio_version_json=None never clears has_audio_version.
            normalized_recast.status = "completed"
            normalized_recast.audio_version_json = None
            session.flush()
            assert normalized_recast.has_audio_version is True

            asm_reg = OutputAssembly(
                session_id=env["session_id"],
                generation_run_id=regular_run.id,
                status="completed",
                settings_json={},
            )
            asm_legacy_recast = OutputAssembly(
                session_id=env["session_id"],
                generation_run_id=legacy_recast.id,
                status="completed",
                settings_json={"audio_version_side": "after"},
            )
            asm_norm_recast = OutputAssembly(
                session_id=env["session_id"],
                generation_run_id=normalized_recast.id,
                status="completed",
                settings_json={"audio_version_side": "after"},
            )
            asm_json_null = OutputAssembly(
                session_id=env["session_id"],
                generation_run_id=json_null_run.id,
                status="completed",
                settings_json={},
            )
            session.add_all([asm_reg, asm_legacy_recast, asm_norm_recast, asm_json_null])
            session.flush()
            reg_id = regular_run.id
            norm_id = normalized_recast.id
            json_null_run_id = json_null_run.id
            asm_reg_id = asm_reg.id
            asm_legacy_id = asm_legacy_recast.id
            asm_norm_id = asm_norm_recast.id
            asm_json_null_id = asm_json_null.id

        # Verify JSON(none_as_null=True) stored SQL NULL (not JSON text 'null') for explicit None,
        # then simulate a legacy raw JSON text 'null' row on json_null_run and poison legacy_recast.
        with closing(sqlite3.connect(paths.database)) as conn:
            assert conn.execute(
                "SELECT audio_version_json FROM generation_runs WHERE id = ?",
                (json_null_run_id,),
            ).fetchone() == (None,)
            conn.execute(
                "UPDATE generation_runs SET audio_version_json = 'null' WHERE id = ?",
                (json_null_run_id,),
            )
            conn.execute(
                "UPDATE generation_runs SET audio_version_json = '{invalid' WHERE id = ?",
                (legacy_recast.id,),
            )
            conn.commit()

        stmts, listener = _capture_sql(database.engine)
        try:
            with database.immediate_session() as session:
                mark_output_assemblies_stale(
                    session,
                    env["session_id"],
                    generation_run_id=reg_id,
                    include_later_runs=True,
                )
        finally:
            event.remove(database.engine, "before_cursor_execute", listener)

        # Regular and legacy JSON-'null' assemblies are marked stale;
        # BOTH legacy recast and Story 8.3 normalized recast stay completed!
        with database.session() as session:
            assert session.get(OutputAssembly, asm_reg_id).status == "stale"
            assert session.get(OutputAssembly, asm_json_null_id).status == "stale"
            assert session.get(OutputAssembly, asm_legacy_id).status == "completed"
            assert session.get(OutputAssembly, asm_norm_id).status == "completed"
        # SQL checked boolean presence, never selected raw audio_version_json blob.
        av_selects = [s for s in stmts if "audio_version_json" in s.lower()]
        assert av_selects and all("is not null" in s.lower() for s in av_selects)

        # publish_generation_take on regular run skips record_audio_version_take and defers audio_version_json.
        wav = _make_wav(paths.uploads / "pub1.wav")
        prepared = env["artifacts"].prepare_registration(wav)
        with mock.patch.object(
            generation_audio_versions, "record_audio_version_take"
        ) as mock_record:
            stmts, listener = _capture_sql(database.engine)
            try:
                with database.immediate_session() as session:
                    seg = plan_blocks.block_by_id(session, env["segment_ids"][0])
                    assert seg is not None
                    publish_generation_take(
                        session,
                        env["artifacts"],
                        GenerationTakePublication(
                            segment=seg,
                            session_id=env["session_id"],
                            run_id=reg_id,
                            output_run_id=reg_id,
                            recast_controls_revision=None,
                            path=wav,
                            kind="tts",
                            duration_ms=100,
                            parent_ids=[],
                            parent_take_id=None,
                            settings={},
                            metadata={},
                            prepared=prepared,
                            expected_selection=None,
                            verification=None,
                        ),
                        usage_event_factory=None,
                        mark_stale=lambda *_a, **_kw: None,
                    )
            finally:
                event.remove(database.engine, "before_cursor_execute", listener)
            mock_record.assert_not_called()
            assert not any("audio_version_json" in s.lower() for s in stmts)

        # publish_generation_take on Story 8.3 run (has_audio_version=True, audio_version_json=None)
        # DOES invoke record_audio_version_take.
        wav2 = _make_wav(paths.uploads / "pub2.wav")
        prepared2 = env["artifacts"].prepare_registration(wav2)
        with mock.patch.object(
            generation_audio_versions, "record_audio_version_take"
        ) as mock_record2:
            with database.immediate_session() as session:
                seg = plan_blocks.block_by_id(session, env["segment_ids"][0])
                assert seg is not None
                publish_generation_take(
                    session,
                    env["artifacts"],
                    GenerationTakePublication(
                        segment=seg,
                        session_id=env["session_id"],
                        run_id=norm_id,
                        output_run_id=norm_id,
                        recast_controls_revision=None,
                        path=wav2,
                        kind="tts",
                        duration_ms=100,
                        parent_ids=[],
                        parent_take_id=None,
                        settings={},
                        metadata={},
                        prepared=prepared2,
                        expected_selection=None,
                        verification=None,
                    ),
                    usage_event_factory=None,
                    mark_stale=lambda *_a, **_kw: None,
                )
            mock_record2.assert_called_once()
    finally:
        database.dispose()


# ---------------------------------------------------------------------------
# Migration 0096: Upgrade, chunked backfill, downgrade, and idempotency
# ---------------------------------------------------------------------------


def test_migration_0096_upgrade_backfill_downgrade_and_idempotency(tmp_path: Path) -> None:
    assert SCHEMA_HEAD == "0097_recast_audio_version_segments"
    env = _bootstrap(
        tmp_path,
        segments=[
            {"text": "Flagged", "speech_block_provenance": {"risk_flags": ["a"]}},
            {"text": "Clean", "speech_block_provenance": {}},
        ],
    )
    db_path = env["paths"].database
    sess_id = env["session_id"]
    rev_id = env["revision_id"]
    blk_flag = env["segment_ids"][0]
    env["database"].dispose()

    cfg = _alembic_config(db_path)

    # Downgrade to 0095 (pre-0096) and insert pre-0096 runs via raw SQL.
    command.downgrade(cfg, "0095_foreign_key_indexes")

    run_reg = str(uuid.uuid4())
    run_int = str(uuid.uuid4())
    run_rec = str(uuid.uuid4())
    run_json_null = str(uuid.uuid4())
    now = "2026-05-01 12:00:00"

    reg_snap = {
        "tts": {"service": "openai_tts", "model": "tts-1", "tts_concurrent_requests": 3},
        "audio": {"sentence_silence_ms": 300},
    }
    int_snap = {
        "tts": {"service": "openai_tts", "model": "tts-1"},
        "interrupted_generation_run_id": run_reg,
        "generation_request_segment_ids": [blk_flag],
    }
    rec_snap = {"tts": {"service": "audio_cpp", "model": "qwen3-tts-0.6b-base"}}
    rec_av = {"version": 1, "kind": "recast", "target_segment_ids": [blk_flag]}

    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        for rid, seq, op_kind, snap, raw_av, legacy_hash in (
            (run_reg, 1, "generate", reg_snap, None, "non-compact-legacy-hash"),
            (run_int, 2, "regenerate", int_snap, None, None),
            (run_rec, 3, "regenerate", rec_snap, json.dumps(rec_av), None),
            # Legacy SQLAlchemy JSON column without none_as_null=True wrote JSON text 'null'.
            (run_json_null, 4, "generate", reg_snap, "null", None),
        ):
            conn.execute(
                "INSERT INTO generation_runs "
                "(id, session_id, plan_revision_id, sequence_number, operation, status, "
                "pause_requested, cancel_requested, resume_source_on_completion, "
                "settings_snapshot_json, audio_version_json, settings_hash, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 'completed', 0, 0, 0, ?, ?, ?, ?, ?)",
                (
                    rid,
                    sess_id,
                    rev_id,
                    seq,
                    op_kind,
                    json.dumps(snap),
                    raw_av,
                    legacy_hash,
                    now,
                    now,
                ),
            )
        conn.commit()

    # Upgrade to head (0097, through 0096).
    command.upgrade(cfg, "head")
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0097_recast_audio_version_segments",
        )
        cols = {row[1] for row in conn.execute("PRAGMA table_info(generation_runs)").fetchall()}
        expected_new_cols = {
            "estimate_service",
            "estimate_model",
            "estimate_concurrency",
            "interrupted_generation_run_id",
            "settings_snapshot_hash",
            "has_audio_version",
            "run_summary_json",
        }
        assert expected_new_cols <= cols

        # Verify backfilled values.
        reg_row = conn.execute(
            "SELECT estimate_service, estimate_model, estimate_concurrency, "
            "interrupted_generation_run_id, settings_snapshot_hash, has_audio_version, run_summary_json "
            "FROM generation_runs WHERE id = ?",
            (run_reg,),
        ).fetchone()
        assert reg_row[:6] == (
            "openai_tts",
            "tts-1",
            3,
            None,
            stable_hash(reg_snap),
            0,
        )
        assert json.loads(reg_row[6])["audio"] == {"sentence_silence_ms": 300}

        int_row = conn.execute(
            "SELECT interrupted_generation_run_id, has_audio_version, run_summary_json "
            "FROM generation_runs WHERE id = ?",
            (run_int,),
        ).fetchone()
        assert int_row[0] == run_reg
        assert int_row[1] == 0
        int_summary = json.loads(int_row[2])
        assert int_summary["has_request_segment_ids"] is True
        assert int_summary["request_segment_ids"] == [blk_flag]

        rec_row = conn.execute(
            "SELECT has_audio_version, run_summary_json FROM generation_runs WHERE id = ?",
            (run_rec,),
        ).fetchone()
        assert rec_row[0] == 1
        assert json.loads(rec_row[1])["uses_segment_speech_references"] is True

        # Pre-0096 JSON text 'null' row must NOT be misclassified as having an audio version.
        json_null_row = conn.execute(
            "SELECT has_audio_version FROM generation_runs WHERE id = ?",
            (run_json_null,),
        ).fetchone()
        assert json_null_row == (0,)

        # Verify all 3 new indexes exist.
        all_indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
        assert {
            "ix_generation_segments_plan_boundary_flags",
            "ix_generation_revision_blocks_rev_removed_ordinal",
            "ix_generation_runs_interrupted_generation_run_id",
        } <= all_indexes

    # Re-run migration 0096 upgrade() directly to confirm strict idempotency.
    mig0096 = _load_migration_0096()
    database = Database(db_path)
    try:
        with (
            database.engine.begin() as conn,
            Operations.context(MigrationContext.configure(conn)),
        ):
            mig0096.upgrade()
    finally:
        database.dispose()

    # Downgrade to 0095 -> removes only 0096 columns & indexes, preserves all rows!
    command.downgrade(cfg, "0095_foreign_key_indexes")
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0095_foreign_key_indexes",
        )
        cols_after_down = {
            row[1] for row in conn.execute("PRAGMA table_info(generation_runs)").fetchall()
        }
        assert not (expected_new_cols & cols_after_down)
        remaining_indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
        assert not (
            {
                "ix_generation_segments_plan_boundary_flags",
                "ix_generation_revision_blocks_rev_removed_ordinal",
                "ix_generation_runs_interrupted_generation_run_id",
            }
            & remaining_indexes
        )
        assert conn.execute("SELECT count(*) FROM generation_runs").fetchone() == (4,)
        assert conn.execute("SELECT count(*) FROM generation_segments").fetchone() == (2,)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

    # Re-upgrade cleanly back to head.
    command.upgrade(cfg, "head")
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0097_recast_audio_version_segments",
        )
        assert conn.execute("SELECT count(*) FROM generation_runs").fetchone() == (4,)
        assert (
            conn.execute(
                "SELECT settings_snapshot_hash FROM generation_runs WHERE id = ?",
                (run_reg,),
            ).fetchone()
            == (stable_hash(reg_snap),)
        )



# ---------------------------------------------------------------------------
# Additional targeted regressions from multi-lens code review
# ---------------------------------------------------------------------------


def test_r6_tts_context_mode_active_and_removed_full_and_compact_parity(tmp_path: Path) -> None:
    from pandrator.web.generation_audio_identity import (
        IDENTITY_KEY,
        AudioIdentityContext,
        take_reuse_reason,
    )

    env = _bootstrap(
        tmp_path,
        segments=[
            {"text": "First active sentence."},
            {"text": "Removed middle sentence."},
            {"text": "Second active sentence."},
            {"text": "Final active sentence."},
        ],
    )
    database: Database = env["database"]
    reader: GenerationSegmentReader = env["reader"]
    settings: WorkspaceSettingsService = env["settings"]
    try:
        removed_id = env["segment_ids"][1]
        with database.immediate_session() as session:
            session.execute(
                generation_revision_blocks_table.update()
                .where(
                    generation_revision_blocks_table.c.revision_id == env["revision_id"],
                    generation_revision_blocks_table.c.block_id == removed_id,
                )
                .values(removed=True)
            )

        for mode in ("before", "both"):
            tts_state = settings.get(env["session_id"], "tts")
            settings.update(
                env["session_id"],
                "tts",
                int(tts_state["revision"]),
                {
                    **(tts_state.get("override") or {}),
                    "service": "openai_tts",
                    "model": "gpt-4o-mini-tts",
                    "tts_context_mode": mode,
                    "performance_context_before": 1,
                    "performance_context_after": 1,
                },
            )
            snapshot, _ = settings.resolve(env["session_id"], sections=["tts", "audio"])

            # Compute unbounded ground truth for every row (active AND removed).
            expected_reasons: dict[str, str] = {}
            with database.session() as session:
                unbounded = AudioIdentityContext(session, snapshot)
                rows = list(
                    session.scalars(
                        select(GenerationSegment)
                        .where(GenerationSegment.plan_revision_id == env["revision_id"])
                        .order_by(GenerationSegment.ordinal)
                    ).all()
                )
                for row in rows:
                    ident = unbounded.for_segment(row)
                    expected_reasons[row.id] = take_reuse_reason(row, None, None, ident)

            # Register a matching completed take on active seg 2 and removed seg 1 using unbounded identity.
            with database.session() as session:
                unbounded = AudioIdentityContext(session, snapshot)
                seg1 = plan_blocks.block_in_revision(session, env["revision_id"], removed_id)
                seg2 = plan_blocks.block_in_revision(session, env["revision_id"], env["segment_ids"][2])
                assert seg1 is not None and seg2 is not None
                id1 = unbounded.for_segment(seg1)
                id2 = unbounded.for_segment(seg2)

            for seg_id, ident, fname in (
                (removed_id, id1, f"rem-{mode}.wav"),
                (env["segment_ids"][2], id2, f"act-{mode}.wav"),
            ):
                wav = _make_wav(env["paths"].uploads / fname)
                art = env["artifacts"].register(
                    wav,
                    kind="audio",
                    role="generation_take",
                    session_id=env["session_id"],
                    metadata={IDENTITY_KEY: ident},
                )
                with database.immediate_session() as session:
                    seg = plan_blocks.block_by_id(session, seg_id)
                    assert seg is not None
                    seg.status = "completed"
                    for existing in session.scalars(
                        select(AudioTake).where(AudioTake.generation_segment_id == seg_id)
                    ).all():
                        existing.is_active = False
                    session.add(
                        AudioTake(
                            generation_segment_id=seg_id,
                            artifact_id=art.id,
                            status="completed",
                            is_active=True,
                            duration_ms=100,
                        )
                    )
                expected_reasons[seg_id] = "reusable"

            for view_name in ("full", "compact"):
                page = reader.list_segments(
                    env["session_id"],
                    cursor=0,
                    limit=10,
                    view=view_name,
                    take_history="selected",
                )
                assert len(page["items"]) == 4
                for item in page["items"]:
                    assert item["audio_reuse_reason"] == expected_reasons[item["id"]], (
                        f"Mismatch for mode={mode}, view={view_name}, seg={item['id']}"
                    )
                    assert item["has_reusable_take"] is (expected_reasons[item["id"]] == "reusable")
    finally:
        database.dispose()


def test_r7_service_resume_pause_cancel_and_job_reconcile_avoid_blob_decodes(
    tmp_path: Path,
) -> None:
    env = _bootstrap(tmp_path, segments=[{"text": "A"}, {"text": "B"}])
    database: Database = env["database"]
    jobs: JobQueue = env["jobs"]
    generation: GenerationService = env["generation"]
    try:
        with database.immediate_session() as session:
            paused_run = GenerationRun(
                session_id=env["session_id"],
                plan_revision_id=env["revision_id"],
                sequence_number=1,
                operation="generate",
                status="paused",
                pause_requested=True,
                settings_snapshot_json={
                    "tts": {"service": "openai_tts", "model": "m1"},
                    "generation_request_segment_ids": env["segment_ids"],
                },
            )
            running_run = GenerationRun(
                session_id=env["session_id"],
                plan_revision_id=env["revision_id"],
                sequence_number=2,
                operation="generate",
                status="running",
                settings_snapshot_json={"tts": {"service": "openai_tts", "model": "m1"}},
            )
            session.add_all([paused_run, running_run])
            session.flush()
            run_job = jobs.enqueue_in_session(
                session,
                "generation.run",
                {"generation_run_id": running_run.id},
                session_id=env["session_id"],
            )
            run_job.status = "running"
            running_run.job_id = run_job.id
            paused_id = paused_run.id
            running_id = running_run.id
            run_job_id = run_job.id

        # Poison both JSON blobs on both runs.
        with closing(sqlite3.connect(env["paths"].database)) as conn:
            conn.execute(
                "UPDATE generation_runs "
                "SET settings_snapshot_json = '{poison', audio_version_json = '{poison'"
            )
            conn.commit()

        stmts, listener = _capture_sql(database.engine)
        try:
            resumed = generation.resume(paused_id)
            assert resumed["status"] == "queued"

            paused_resp = generation.request_pause(running_id)
            assert paused_resp["status"] == "pausing"

            with database.immediate_session() as session:
                canceled_resp = generation.cancel_in_session(session, running_id)
                assert canceled_resp["status"] == "cancel_requested"

            with database.immediate_session() as session:
                job_row = session.get(Job, run_job_id)
                assert job_row is not None
                job_row.status = "failed"
                jobs._reconcile_generation_run_for_job_locked(session, job_row)
                reconciled = session.get(
                    GenerationRun,
                    running_id,
                    options=[
                        defer(GenerationRun.settings_snapshot_json, raiseload=True),
                        defer(GenerationRun.audio_version_json, raiseload=True),
                    ],
                )
                assert reconciled is not None
                assert reconciled.status == "failed"
        finally:
            event.remove(database.engine, "before_cursor_execute", listener)

        assert not any("settings_snapshot_json" in s.lower() for s in stmts)
        assert not any("audio_version_json" in s.lower() for s in stmts)
    finally:
        database.dispose()


def test_r7_answering_run_and_standalone_regenerate_selection_defer_blobs(
    tmp_path: Path,
) -> None:
    from pandrator.web.generation_run_selection import resolve_generation_run_take_ids

    env = _bootstrap(tmp_path, segments=[{"text": "S0"}, {"text": "S1"}])
    database: Database = env["database"]
    try:
        with database.immediate_session() as session:
            source_run = GenerationRun(
                session_id=env["session_id"],
                plan_revision_id=env["revision_id"],
                sequence_number=1,
                operation="generate",
                status="completed",
                settings_snapshot_json={"tts": {"service": "openai_tts"}},
            )
            session.add(source_run)
            session.flush()
            in_place_regen = GenerationRun(
                session_id=env["session_id"],
                plan_revision_id=env["revision_id"],
                source_generation_run_id=source_run.id,
                output_generation_run_id=source_run.id,
                sequence_number=2,
                operation="regenerate",
                status="completed",
                settings_snapshot_json={
                    "tts": {"service": "openai_tts"},
                    "generation_request_segment_ids": [env["segment_ids"][0]],
                },
            )
            standalone_empty = GenerationRun(
                session_id=env["session_id"],
                plan_revision_id=env["revision_id"],
                sequence_number=3,
                operation="regenerate",
                status="completed",
                settings_snapshot_json={
                    "tts": {"service": "openai_tts"},
                    "generation_request_segment_ids": [],
                },
            )
            standalone_nonempty = GenerationRun(
                session_id=env["session_id"],
                plan_revision_id=env["revision_id"],
                sequence_number=4,
                operation="regenerate",
                status="completed",
                settings_snapshot_json={
                    "tts": {"service": "openai_tts"},
                    "generation_request_segment_ids": [env["segment_ids"][0]],
                    "generation_selection_guards": {
                        env["segment_ids"][1]: {"artifact_id": "unused-guard"}
                    },
                },
            )
            standalone_no_guards = GenerationRun(
                session_id=env["session_id"],
                plan_revision_id=env["revision_id"],
                sequence_number=5,
                operation="regenerate",
                status="completed",
                settings_snapshot_json={
                    "tts": {"service": "openai_tts"},
                    "generation_request_segment_ids": [env["segment_ids"][0]],
                },
            )
            session.add_all(
                [in_place_regen, standalone_empty, standalone_nonempty, standalone_no_guards]
            )
            session.flush()
            take0 = AudioTake(
                generation_segment_id=env["segment_ids"][0],
                generation_run_id=source_run.id,
                status="completed",
                is_active=True,
                duration_ms=100,
            )
            take1 = AudioTake(
                generation_segment_id=env["segment_ids"][1],
                generation_run_id=source_run.id,
                status="completed",
                is_active=True,
                duration_ms=100,
            )
            session.add_all([take0, take1])
            session.flush()
            ids = (
                in_place_regen.id,
                standalone_empty.id,
                standalone_nonempty.id,
                standalone_no_guards.id,
            )
            expected_takes = {env["segment_ids"][0]: take0.id, env["segment_ids"][1]: take1.id}

        # Poison blobs on all runs.
        with closing(sqlite3.connect(env["paths"].database)) as conn:
            conn.execute(
                "UPDATE generation_runs "
                "SET settings_snapshot_json = '{poison', audio_version_json = '{poison'"
            )
            conn.commit()

        stmts, listener = _capture_sql(database.engine)
        try:
            with database.session() as session:
                for run_id in ids:
                    run_row = session.get(
                        GenerationRun,
                        run_id,
                        options=[
                            defer(GenerationRun.settings_snapshot_json, raiseload=True),
                            defer(GenerationRun.audio_version_json, raiseload=True),
                        ],
                    )
                    assert run_row is not None
                    # All scoped_ids are already in `selected` or summary short-circuits -> 0 blob decodes!
                    resolved = resolve_generation_run_take_ids(
                        session, run_row, segment_ids=env["segment_ids"]
                    )
                    assert resolved == expected_takes
                # Also verify standalone_empty & standalone_no_guards with unscoped call (segment_ids=None).
                for run_id in (ids[1], ids[3]):
                    run_row = session.get(
                        GenerationRun,
                        run_id,
                        options=[
                            defer(GenerationRun.settings_snapshot_json, raiseload=True),
                            defer(GenerationRun.audio_version_json, raiseload=True),
                        ],
                    )
                    assert run_row is not None
                    assert resolve_generation_run_take_ids(session, run_row) == expected_takes
        finally:
            event.remove(database.engine, "before_cursor_execute", listener)

        assert not any("settings_snapshot_json" in s.lower() for s in stmts)
        assert not any("audio_version_json" in s.lower() for s in stmts)
    finally:
        database.dispose()


def test_r7_comparison_exports_fail_closed_on_has_audio_version_without_json(
    tmp_path: Path,
) -> None:
    env = _bootstrap(tmp_path, segments=[{"text": "Clip 1"}])
    database: Database = env["database"]
    paths: DataPaths = env["paths"]
    try:
        wav = _make_wav(paths.uploads / "fc.wav")
        artifact = env["artifacts"].register(
            wav, kind="audio", role="generation_take", session_id=env["session_id"]
        )
        with database.immediate_session() as session:
            regular = GenerationRun(
                session_id=env["session_id"],
                plan_revision_id=env["revision_id"],
                sequence_number=1,
                operation="generate",
                status="completed",
                settings_snapshot_json={"tts": {"service": "openai_tts"}},
            )
            norm_av = GenerationRun(
                session_id=env["session_id"],
                plan_revision_id=env["revision_id"],
                sequence_number=2,
                operation="regenerate",
                status="completed",
                settings_snapshot_json={"tts": {"service": "openai_tts"}},
                audio_version_json=None,
                has_audio_version=True,
            )
            session.add_all([regular, norm_av])
            session.flush()
            take = AudioTake(
                generation_segment_id=env["segment_ids"][0],
                generation_run_id=regular.id,
                artifact_id=artifact.id,
                status="completed",
                is_active=True,
                duration_ms=100,
            )
            session.add(take)
            session.flush()
            regular_id, norm_av_id, take_id = regular.id, norm_av.id, take.id

        # 1. prepare_comparison_export fails closed when has_audio_version=True and audio_version_json=None.
        with pytest.raises(ValueError, match="invalid audio-version"):
            prepare_comparison_export(
                database,
                paths,
                env["session_id"],
                {
                    "output_format": "wav",
                    "gap_ms": 0,
                    "clips": [
                        {
                            "generation_run_id": norm_av_id,
                            "segment_id": env["segment_ids"][0],
                            "audio_version_side": "after",
                        }
                    ],
                },
            )

        # 2. revalidate_comparison_export_in_session also fails closed if the run is flipped.
        prepared = prepare_comparison_export(
            database,
            paths,
            env["session_id"],
            {
                "output_format": "wav",
                "gap_ms": 0,
                "clips": [
                    {
                        "generation_run_id": regular_id,
                        "segment_id": env["segment_ids"][0],
                        "audio_version_side": "after",
                        "take_id": take_id,
                    }
                ],
            },
        )
        with database.immediate_session() as session:
            run_row = session.get(GenerationRun, regular_id)
            assert run_row is not None
            run_row.has_audio_version = True
            run_row.audio_version_json = None
        with database.session() as session, pytest.raises(ValueError, match="invalid audio-version"):
            revalidate_comparison_export_in_session(session, prepared)
    finally:
        database.dispose()


def test_r7_workflow_generation_execution_defers_audio_version_json(tmp_path: Path) -> None:
    import threading

    from pandrator.web.accounts.execution_actor import actor_from_storage, execution_actor_scope
    from pandrator.web.api import create_app
    from pandrator.web.auth import BootstrapTokenStore
    from pandrator.web.job_execution import current_job_lease
    from pandrator.web.models import JobActorRecord, utcnow

    bootstrap = BootstrapTokenStore()
    token = bootstrap.issue()
    app = create_app(data_root=str(tmp_path / "app"), testing=True, bootstrap_tokens=bootstrap)
    database: Database = app.extensions["pandrator"]["database"]
    try:
        client = app.test_client()
        csrf = client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()["csrf_token"]
        headers = {"X-CSRF-Token": csrf}
        session_id = client.post(
            "/api/v1/sessions",
            json={"name": "ExecDefer", "workflow_kind": "audiobook"},
            headers=headers,
        ).get_json()["id"]
        plan = client.post(
            f"/api/v1/sessions/{session_id}/generation-plan",
            json={"segments": [{"text": "One"}, {"text": "Two"}]},
            headers=headers,
        )
        assert plan.status_code == 201
        started = client.post(
            f"/api/v1/sessions/{session_id}/generation-runs",
            json={},
            headers=headers,
        )
        assert started.status_code == 202
        run_id = started.get_json()["id"]
        job_id = started.get_json()["job_id"]

        with database.immediate_session() as session:
            job = session.get(Job, job_id)
            assert job is not None
            payload = dict(job.payload_json or {})
            lease_gen = int(job.lease_generation or 0) + 1
            job.status = "running"
            job.lease_owner = "test-worker"
            job.lease_generation = lease_gen
            job.lease_expires_at = utcnow() + timedelta(minutes=5)
            record = session.get(JobActorRecord, job.id)
            assert record is not None
            actor = actor_from_storage(record.user_id, record.auth_revision, record.context_json)
            assert actor is not None

        poisoned = False

        def _progress(_value: float, detail: str | None = None) -> None:
            nonlocal poisoned
            # After initial startup load finishes, poison audio_version_json and request cancel
            # so the per-segment loop hits session.get(GenerationRun, run_id, options=[...]).
            if not poisoned and detail and detail != "Checking speech plan and voice references":
                poisoned = True
                with closing(sqlite3.connect(app.extensions["pandrator"]["paths"].database)) as conn:
                    conn.execute(
                        "UPDATE generation_runs "
                        "SET cancel_requested = 1, audio_version_json = '{poison' "
                        "WHERE id = ?",
                        (run_id,),
                    )
                    conn.commit()

        handlers = app.extensions["pandrator"]["workflow_handlers"]
        lease_token = current_job_lease.set(
            {"job_id": job_id, "owner_id": "test-worker", "lease_generation": lease_gen}
        )
        try:
            with execution_actor_scope(actor):
                result = handlers.run_generation(
                    {**payload, "_job_id": job_id, "_lease_generation": lease_gen},
                    _progress,
                    threading.Event(),
                )
        finally:
            current_job_lease.reset(lease_token)
        assert poisoned is True
        assert result["status"] == "canceled"
    finally:
        database.dispose()


def test_r7_before_update_preflush_freshness_and_request_segment_id_truncation(
    tmp_path: Path,
) -> None:
    from pandrator.web.generation_run_summary import (
        run_audio_settings,
        run_request_segment_ids,
        run_settings_snapshot_hash,
        run_tts_resource_keys,
        run_uses_segment_speech_references,
    )

    env = _bootstrap(tmp_path, segments=[{"text": "Line 0"}])
    database: Database = env["database"]
    try:
        many_ids = [f"seg-{i:03d}" for i in range(70)]
        with database.immediate_session() as session:
            run = GenerationRun(
                session_id=env["session_id"],
                plan_revision_id=env["revision_id"],
                sequence_number=1,
                operation="regenerate",
                status="queued",
                settings_snapshot_json={
                    "tts": {"service": "openai_tts", "model": "tts-1", "tts_concurrent_requests": 2},
                    "audio": {"sentence_silence_ms": 200},
                    "interrupted_generation_run_id": "root-a",
                    "generation_request_segment_ids": many_ids,
                },
            )
            session.add(run)
            session.flush()
            run_id = run.id

            # > 64 IDs are truncated in run_summary_json, yet run_request_segment_ids returns all 70.
            summary = run.run_summary_json
            assert isinstance(summary, dict)
            assert summary["has_request_segment_ids"] is True
            assert summary["has_nonempty_request_segment_ids"] is True
            assert summary["request_segment_ids"] is None
            assert summary["request_segment_ids_truncated"] is True
            assert run_request_segment_ids(run) == (True, many_ids)

            # Mutate settings_snapshot_json and audio_version_json BEFORE flush:
            # summary readers must immediately reflect pending changes (no stale promoted values).
            updated_snapshot = {
                "tts": {"service": "audio_cpp", "model": "qwen3-tts-0.6b-base", "tts_concurrent_requests": 4},
                "audio": {"sentence_silence_ms": 450},
                "interrupted_generation_run_id": "root-b",
                "generation_request_segment_ids": ["seg-only-one"],
            }
            run.settings_snapshot_json = updated_snapshot
            run.audio_version_json = {"version": 1, "kind": "recast"}

            assert run_settings_snapshot_hash(run) == stable_hash(updated_snapshot)
            assert run_audio_settings(run) == {"sentence_silence_ms": 450}
            assert run_uses_segment_speech_references(run) is True
            assert run_request_segment_ids(run) == (True, ["seg-only-one"])
            assert interrupted_run_id(run) == "root-b"
            assert run_tts_resource_keys(run)

            # Flushing triggers before_update and persists all synced promoted columns.
            session.flush()
            assert run.estimate_service == "audio_cpp"
            assert run.estimate_model == "qwen3-tts-0.6b-base"
            assert run.estimate_concurrency == 4
            assert run.interrupted_generation_run_id == "root-b"
            assert run.settings_snapshot_hash == stable_hash(updated_snapshot)
            assert run.has_audio_version is True
            assert run.run_summary_json["request_segment_ids"] == ["seg-only-one"]
            assert run.run_summary_json["request_segment_ids_truncated"] is False

        with database.session() as session:
            reloaded = session.get(GenerationRun, run_id)
            assert reloaded is not None
            assert reloaded.estimate_service == "audio_cpp"
            assert reloaded.interrupted_generation_run_id == "root-b"
            assert reloaded.has_audio_version is True
    finally:
        database.dispose()


def test_r6_multiword_ascii_search_prefilter_and_boundary_flags_combo(tmp_path: Path) -> None:
    segments = [
        {
            "text": "She poured a stiff flask of coffee before dawn.",
            "speech_block_provenance": {"risk_flags": ["long"]},
        },
        {
            "text": "Another stiff flask of coffee without any risk.",
            "speech_block_provenance": {},
        },
        {
            "text": "Unrelated tea cup sentence.",
            "speech_block_provenance": {"risk_flags": ["overlap"]},
        },
    ]
    env = _bootstrap(tmp_path, segments=segments)
    database: Database = env["database"]
    reader: GenerationSegmentReader = env["reader"]
    try:
        # Multi-word ASCII query must produce non-empty SQL prefilter clauses (not dropped).
        clauses = generation_search.sql_prefilter_clauses(
            GenerationSegment.text, "stiff flask of coffee", match_case=False
        )
        assert clauses, "Expected non-empty SQL prefilter clauses for multi-word ASCII query"

        flagged_match = reader.list_segments(
            env["session_id"],
            limit=50,
            q="stiff flask of coffee",
            boundary_flags=True,
            view="compact",
        )
        assert flagged_match["total"] == 1
        assert [item["id"] for item in flagged_match["items"]] == [env["segment_ids"][0]]

        unflagged_match = reader.list_segments(
            env["session_id"],
            limit=50,
            q="stiff flask of coffee",
            boundary_flags=False,
            view="compact",
        )
        assert unflagged_match["total"] == 1
        assert [item["id"] for item in unflagged_match["items"]] == [env["segment_ids"][1]]
    finally:
        database.dispose()


def test_r6_for_segments_rejects_bare_string(tmp_path: Path) -> None:
    env = _bootstrap(tmp_path, segments=[{"text": "Only"}])
    database: Database = env["database"]
    try:
        with database.session() as session:
            idx = SegmentSpeechReferenceIndex(session)
            with pytest.raises(TypeError, match="not a string"):
                idx.for_segments(env["session_id"], env["segment_ids"][0])  # type: ignore[arg-type]
    finally:
        database.dispose()


def test_migration_0096_multichunk_backfill_and_mismatched_index_guard(tmp_path: Path) -> None:
    env = _bootstrap(tmp_path, segments=[{"text": "One"}])
    db_path = env["paths"].database
    sess_id = env["session_id"]
    rev_id = env["revision_id"]
    env["database"].dispose()

    cfg = _alembic_config(db_path)
    command.downgrade(cfg, "0095_foreign_key_indexes")

    run_ids = [f"run-{i:03d}" for i in range(5)]
    now = "2026-05-01 12:00:00"
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        for idx, rid in enumerate(run_ids, start=1):
            snap = {"tts": {"service": "openai_tts", "model": f"m-{idx}"}}
            conn.execute(
                "INSERT INTO generation_runs "
                "(id, session_id, plan_revision_id, sequence_number, operation, status, "
                "pause_requested, cancel_requested, resume_source_on_completion, "
                "settings_snapshot_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'generate', 'completed', 0, 0, 0, ?, ?, ?)",
                (rid, sess_id, rev_id, idx, json.dumps(snap), now, now),
            )
        conn.commit()

    # 1. Patch _CHUNK = 2 to verify multi-chunk keyset pagination backfills all 5 runs.
    mig0096 = _load_migration_0096()
    database = Database(db_path)
    try:
        with (
            mock.patch.object(mig0096, "_CHUNK", 2),
            database.engine.begin() as conn,
            Operations.context(MigrationContext.configure(conn)),
        ):
            mig0096.upgrade()
    finally:
        database.dispose()

    with closing(sqlite3.connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT id, estimate_model, settings_snapshot_hash FROM generation_runs ORDER BY id"
        ).fetchall()
        assert len(rows) == 5
        for idx, (rid, model, snap_hash) in enumerate(rows, start=1):
            assert rid == f"run-{idx - 1:03d}"
            assert model == f"m-{idx}"
            assert snap_hash is not None

        # 2. Replace partial index with mismatched definition (missing WHERE clause) -> RuntimeError.
        conn.execute("DROP INDEX ix_generation_segments_plan_boundary_flags")
        conn.execute(
            "CREATE INDEX ix_generation_segments_plan_boundary_flags "
            "ON generation_segments (id)"
        )
        conn.commit()

    database2 = Database(db_path)
    try:
        with (
            database2.engine.begin() as conn,
            Operations.context(MigrationContext.configure(conn)),
            pytest.raises(RuntimeError, match="ix_generation_segments_plan_boundary_flags"),
        ):
            mig0096.upgrade()
    finally:
        database2.dispose()


def test_r7_http_generation_segments_endpoint_parity(tmp_path: Path) -> None:
    from pandrator.web.api import create_app
    from pandrator.web.auth import BootstrapTokenStore

    bootstrap = BootstrapTokenStore()
    token = bootstrap.issue()
    app = create_app(data_root=str(tmp_path / "http"), testing=True, bootstrap_tokens=bootstrap)
    database: Database = app.extensions["pandrator"]["database"]
    try:
        client = app.test_client()
        csrf = client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()["csrf_token"]
        headers = {"X-CSRF-Token": csrf}
        session_id = client.post(
            "/api/v1/sessions",
            json={"name": "HttpParity", "workflow_kind": "audiobook"},
            headers=headers,
        ).get_json()["id"]
        created_plan = client.post(
            f"/api/v1/sessions/{session_id}/generation-plan",
            json={
                "segments": [
                    {"text": "Flagged coffee line."},
                    {"text": "Clean coffee line."},
                ]
            },
            headers=headers,
        )
        assert created_plan.status_code == 201, created_plan.get_json()
        rev_id = created_plan.get_json()["active_revision_id"]
        with database.immediate_session() as session:
            first_seg = session.scalar(
                select(GenerationSegment)
                .where(
                    GenerationSegment.plan_revision_id == rev_id,
                    GenerationSegment.ordinal == 0,
                )
            )
            assert first_seg is not None
            first_seg.speech_block_provenance_json = {"risk_flags": ["long"]}

        generation_svc: GenerationService = app.extensions["pandrator"]["generation"]
        for query_str, kwargs in (
            ("view=compact", {"view": "compact"}),
            ("view=full&boundary_flags=true", {"view": "full", "boundary_flags": True}),
            (
                "view=compact&q=coffee&boundary_flags=false",
                {"view": "compact", "q": "coffee", "boundary_flags": False},
            ),
        ):
            resp = client.get(f"/api/v1/sessions/{session_id}/generation-segments?{query_str}")
            assert resp.status_code == 200, resp.get_json()
            expected = generation_svc.list_segments(session_id, **kwargs)
            assert resp.get_json() == expected
    finally:
        database.dispose()
