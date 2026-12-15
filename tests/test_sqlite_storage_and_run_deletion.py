"""Regression tests for SQLite pragmas, foreign-key indexes, and batched run deletion."""

from __future__ import annotations

import gzip
import importlib.util
import sqlite3
import uuid
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import event, insert, select
from sqlalchemy.exc import OperationalError

from pandrator.logic.dubbing.repair_markers import (
    EARLY_REPAIR_MARKER_KEY,
    EARLY_REPAIR_REASON,
)
from pandrator.runtime import DataPaths
from pandrator.web import database as database_module
from pandrator.web.api import create_app
from pandrator.web.artifacts import ArtifactService
from pandrator.web.auth import BootstrapTokenStore
from pandrator.web.database import (
    SCHEMA_HEAD,
    SQLITE_CACHE_SIZE_KIB,
    WAL_SIZE_LIMIT_BYTES,
    Database,
    _pending_upgrade_steps,
    create_database_engine,
    sqlite_url,
    upgrade_database,
)
from pandrator.web.models import (
    Artifact,
    ArtifactEdge,
    AudioTake,
    ExportRecord,
    GenerationPlanRevision,
    GenerationRun,
    Job,
    OutputAssembly,
    SourceRecord,
    WorkflowRun,
    generation_revision_blocks_table,
    generation_run_takes_table,
)
from pandrator.web.projects.artifact_identity import resolve_artifact_ownership

MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "pandrator/web/migrations"
MIGRATION_0095_PATH = MIGRATIONS_DIR / "versions/0095_foreign_key_indexes.py"
PRE_0095_FIXTURE = Path(__file__).resolve().parents[1] / "tests/fixtures/schema-0089-cast-book.sql.gz"


def _load_0095_indexes() -> tuple[tuple[str, str, list[str]], ...]:
    spec = importlib.util.spec_from_file_location("migration0095", MIGRATION_0095_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return tuple(module.INDEXES)


EXPECTED_0095_INDEXES = _load_0095_indexes()


def _alembic_config(path: Path) -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR).replace("%", "%%"))
    config.set_main_option("sqlalchemy.url", sqlite_url(path).replace("%", "%%"))
    return config


def _unindexed_foreign_keys(db_path: Path) -> list[tuple[str, list[str], str]]:
    """Return every foreign key not covered by a leading non-partial index or primary-key column."""
    with closing(sqlite3.connect(db_path)) as conn:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            ).fetchall()
        ]
        missing: list[tuple[str, list[str], str]] = []
        for table in tables:
            quoted_table = table.replace('"', '""')
            by_id: dict[int, list[tuple[int, str, str]]] = {}
            for row in conn.execute(f'PRAGMA foreign_key_list("{quoted_table}")').fetchall():
                by_id.setdefault(int(row[0]), []).append((int(row[1]), str(row[3]), str(row[2])))
            if not by_id:
                continue
            index_prefixes: list[list[str]] = []
            for idx in conn.execute(f'PRAGMA index_list("{quoted_table}")').fetchall():
                # SQLite cannot use partial indexes for foreign-key enforcement.
                if int(idx[4]) != 0:
                    continue
                quoted_idx = str(idx[1]).replace('"', '""')
                cols: list[str] = []
                for col in sorted(
                    conn.execute(f'PRAGMA index_info("{quoted_idx}")').fetchall(),
                    key=lambda item: int(item[0]),
                ):
                    if col[2] is None:
                        break
                    cols.append(str(col[2]))
                if cols:
                    index_prefixes.append(cols)
            pk_cols = [
                str(col[1])
                for col in sorted(
                    [
                        row
                        for row in conn.execute(f'PRAGMA table_info("{quoted_table}")').fetchall()
                        if int(row[5]) > 0
                    ],
                    key=lambda item: int(item[5]),
                )
            ]
            if pk_cols:
                index_prefixes.append(pk_cols)
            for _fk_id, parts in sorted(by_id.items()):
                cols = [col for _seq, col, _ref in sorted(parts)]
                ref = parts[0][2]
                if not any(prefix[: len(cols)] == cols for prefix in index_prefixes):
                    missing.append((table, cols, ref))
        return missing


def _all_explicit_indexes(db_path: Path) -> dict[str, set[str]]:
    with closing(sqlite3.connect(db_path)) as conn:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            ).fetchall()
        ]
        result: dict[str, set[str]] = {}
        for table in tables:
            quoted_table = table.replace('"', '""')
            names = {
                str(row[1])
                for row in conn.execute(f'PRAGMA index_list("{quoted_table}")').fetchall()
                if not str(row[1]).startswith("sqlite_autoindex")
            }
            result[table] = names
        return result


def _count_sql(engine: Any):
    counts = {"total": 0, "select": 0, "update": 0, "delete": 0, "insert": 0, "other": 0}

    def _listener(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        head = statement.lstrip().split(None, 1)[0].upper() if statement.strip() else ""
        counts["total"] += 1
        if head == "SELECT":
            counts["select"] += 1
        elif head == "UPDATE":
            counts["update"] += 1
        elif head == "DELETE":
            counts["delete"] += 1
        elif head == "INSERT":
            counts["insert"] += 1
        else:
            counts["other"] += 1

    class _Counter:
        def __enter__(self) -> dict[str, int]:
            event.listen(engine, "before_cursor_execute", _listener)
            return counts

        def __exit__(self, *_exc: Any) -> None:
            event.remove(engine, "before_cursor_execute", _listener)

    return _Counter()


def _bootstrap_workspace(tmp_path: Path, segment_count: int) -> dict[str, Any]:
    bootstrap = BootstrapTokenStore()
    app = create_app(data_root=str(tmp_path), testing=True, bootstrap_tokens=bootstrap)
    services = app.extensions["pandrator"]
    client = app.test_client()
    token = bootstrap.issue()
    csrf = client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()["csrf_token"]
    headers = {"X-CSRF-Token": csrf}
    session_id = client.post(
        "/api/v1/sessions",
        json={"name": "Scale test", "workflow_kind": "audiobook"},
        headers=headers,
    ).get_json()["id"]
    generation = services["generation"]
    plan = generation.create_plan(
        session_id,
        source_revision_id=None,
        settings={},
        segments=[{"text": f"Segment {index}."} for index in range(segment_count)],
    )
    revision_id = plan["active_revision_id"]
    segment_ids = [
        item["id"] for item in generation.list_segments(session_id, limit=max(segment_count, 50))["items"]
    ]
    return {
        "app": app,
        "client": client,
        "headers": headers,
        "services": services,
        "database": services["database"],
        "generation": generation,
        "artifacts": services["artifacts"],
        "paths": services["paths"],
        "session_id": session_id,
        "revision_id": revision_id,
        "segment_ids": segment_ids,
    }


def _make_artifact(
    session: Any,
    *,
    paths: DataPaths,
    session_id: str,
    role: str = "generation_take",
    state: str = "current",
    write_file: bool = False,
) -> tuple[Artifact, Path]:
    ownership = resolve_artifact_ownership(session, session_id=session_id)
    artifact_id = str(uuid.uuid4())
    relative_path = f"sessions/{session_id}/{role}/{artifact_id}.wav"
    managed = paths.managed_path(relative_path)
    if write_file:
        managed.parent.mkdir(parents=True, exist_ok=True)
        managed.write_bytes(b"RIFFtest")
    artifact = Artifact(
        id=artifact_id,
        workspace_id=ownership.workspace_id,
        project_id=ownership.project_id,
        session_id=session_id,
        kind="audio",
        role=role,
        relative_path=relative_path,
        mime_type="audio/wav",
        size_bytes=8,
        content_hash=uuid.uuid4().hex,
        state=state,
        metadata_json={},
    )
    session.add(artifact)
    return artifact, managed


# ---------------------------------------------------------------------------
# R1: SQLite WAL pragmas and non-WAL fallback
# ---------------------------------------------------------------------------


def test_sqlite_wal_connection_pragmas_and_error_cleanup(tmp_path: Path, monkeypatch) -> None:
    db_path = tmp_path / "pragmas.sqlite3"
    engine = create_database_engine(db_path, autocheckpoint_pages=10_000)
    try:
        with engine.connect() as conn:
            assert int(conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one()) == 1
            assert str(conn.exec_driver_sql("PRAGMA journal_mode").scalar_one()).lower() == "wal"
            assert int(conn.exec_driver_sql("PRAGMA synchronous").scalar_one()) == 1
            assert int(conn.exec_driver_sql("PRAGMA cache_size").scalar_one()) == -SQLITE_CACHE_SIZE_KIB
            assert int(conn.exec_driver_sql("PRAGMA temp_store").scalar_one()) == 2
            assert (
                int(conn.exec_driver_sql("PRAGMA journal_size_limit").scalar_one())
                == WAL_SIZE_LIMIT_BYTES
            )
            assert int(conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one()) == 30000
            assert int(conn.exec_driver_sql("PRAGMA wal_autocheckpoint").scalar_one()) == 10_000
    finally:
        engine.dispose()

    # Re-opening an existing WAL database applies the same pragmas.
    reopened = create_database_engine(db_path)
    try:
        with reopened.connect() as conn:
            assert int(conn.exec_driver_sql("PRAGMA synchronous").scalar_one()) == 1
            assert int(conn.exec_driver_sql("PRAGMA cache_size").scalar_one()) == -64000
            assert int(conn.exec_driver_sql("PRAGMA temp_store").scalar_one()) == 2
    finally:
        reopened.dispose()

    # A PRAGMA failure closes the raw DBAPI connection and re-raises.
    closed: list[bool] = []

    class _FailingCursor(sqlite3.Cursor):
        def execute(self, sql: str, *args: Any, **kwargs: Any):
            if "temp_store" in sql:
                raise sqlite3.OperationalError("simulated pragma failure")
            return super().execute(sql, *args, **kwargs)

    class _TrackingConnection(database_module._TimedConnection):
        def cursor(self, *args: Any, **kwargs: Any):
            return super().cursor(_FailingCursor)

        def close(self) -> None:
            closed.append(True)
            super().close()

    monkeypatch.setattr(database_module, "_TimedConnection", _TrackingConnection)
    failing_engine = create_database_engine(tmp_path / "failing.sqlite3")
    try:
        with pytest.raises(OperationalError, match="simulated pragma failure"):
            with failing_engine.connect():
                pass
        assert closed, "connection should be closed when PRAGMA configuration fails"
    finally:
        failing_engine.dispose()


def test_sqlite_non_wal_journal_mode_does_not_downgrade_synchronous(
    tmp_path: Path, monkeypatch
) -> None:
    # In-memory SQLite returns journal_mode='memory' for PRAGMA journal_mode=WAL.
    monkeypatch.setattr(database_module, "sqlite_url", lambda _path: "sqlite:///:memory:")
    engine = create_database_engine(tmp_path / "ignored.sqlite3")
    try:
        with engine.connect() as conn:
            journal_mode = str(conn.exec_driver_sql("PRAGMA journal_mode").scalar_one()).lower()
            synchronous = int(conn.exec_driver_sql("PRAGMA synchronous").scalar_one())
            cache_size = int(conn.exec_driver_sql("PRAGMA cache_size").scalar_one())
            temp_store = int(conn.exec_driver_sql("PRAGMA temp_store").scalar_one())
        assert journal_mode != "wal"
        assert synchronous == 2  # FULL preserved when not in WAL mode
        assert cache_size == -SQLITE_CACHE_SIZE_KIB
        assert temp_store == 2
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# R2: Migration 0095 foreign-key indexes, roundtrip, and EXPLAIN QUERY PLAN
# ---------------------------------------------------------------------------


def test_0095_fresh_and_legacy_upgrade_cover_all_foreign_keys_and_query_plans(
    tmp_path: Path,
) -> None:
    fresh = tmp_path / "fresh.sqlite3"
    assert ScriptDirectory.from_config(_alembic_config(fresh)).get_current_head() == SCHEMA_HEAD
    upgrade_database(fresh)
    assert _unindexed_foreign_keys(fresh) == []
    fresh_indexes = _all_explicit_indexes(fresh)
    for index_name, table_name, _cols in EXPECTED_0095_INDEXES:
        assert index_name in fresh_indexes[table_name]

    # The fork and upstream both shipped a 0095, then a migration after each line's
    # head. A database from either line, or one stopped between them, gets the other
    # line's steps and the same schema.
    pairs = [
        ("0097_recast_audio_version_segments", "0095_revision_attribution"),
        ("0098_join_revision_attribution", "0096_link_submission_note"),
        ("0099_join_link_submission_note", "0097_translation_branch_holds"),
    ]
    for pair, (fork, upstream) in enumerate(pairs):
        for number, shipped in enumerate([(fork,), (upstream,), (fork, upstream)]):
            path = tmp_path / f"shipped-{pair}-{number}.sqlite3"
            config = _alembic_config(path)
            for revision in shipped:
                command.upgrade(config, revision)
            if len(shipped) == 1:
                missing = {fork, upstream} - set(shipped)
                pending = {name for name, _ in _pending_upgrade_steps(config, shipped[0])}
                assert missing < pending
            upgrade_database(path)
            assert _all_explicit_indexes(path) == fresh_indexes
            with closing(sqlite3.connect(path)) as conn:
                assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [
                    (SCHEMA_HEAD,)
                ]
                columns = {
                    row[1] for row in conn.execute("PRAGMA table_info(document_revisions)")
                }
                assert "attribution_json" in columns
                columns = {
                    row[1]
                    for row in conn.execute("PRAGMA table_info(project_link_submissions)")
                }
                assert "rejection_note" in columns
                tables = {
                    row[0]
                    for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
                }
                assert "translation_branch_holds" in tables

    # Genuine populated pre-0095 fixture upgrade: created before any new ORM index=True
    # declarations existed, so any entry omitted from 0095_foreign_key_indexes.INDEXES
    # would remain unindexed after upgrade_database().
    populated_legacy = tmp_path / "populated-0089.sqlite3"
    assert PRE_0095_FIXTURE.is_file()
    sql_dump = gzip.decompress(PRE_0095_FIXTURE.read_bytes()).decode("utf-8")
    with closing(sqlite3.connect(populated_legacy)) as conn:
        conn.executescript(sql_dump)
        conn.commit()
    assert _unindexed_foreign_keys(populated_legacy), "pre-0095 fixture should have unindexed FKs"

    upgrade_database(populated_legacy)
    assert _unindexed_foreign_keys(populated_legacy) == []
    assert _all_explicit_indexes(populated_legacy) == fresh_indexes
    with closing(sqlite3.connect(populated_legacy)) as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        # Verify EXPLAIN QUERY PLAN uses every one of the 35 newly added indexes.
        for index_name, table_name, columns in EXPECTED_0095_INDEXES:
            plan = conn.execute(
                f'EXPLAIN QUERY PLAN SELECT 1 FROM "{table_name}" WHERE "{columns[0]}" = ?',
                ("probe-id",),
            ).fetchall()
            plan_text = " ".join(str(row[3]) for row in plan)
            assert index_name in plan_text, f"{table_name}.{columns[0]} plan was: {plan_text}"

    # Verify a pre-existing index with the same name but wrong shape is rejected by 0095.
    bad_shape = tmp_path / "bad-shape.sqlite3"
    upgrade_database(bad_shape)
    bad_cfg = _alembic_config(bad_shape)
    command.downgrade(bad_cfg, "0094_generation_run_takes")
    with closing(sqlite3.connect(bad_shape)) as conn:
        conn.execute('CREATE UNIQUE INDEX "ix_exports_artifact_id" ON exports (artifact_id)')
        conn.commit()
    with pytest.raises(RuntimeError, match="ix_exports_artifact_id"):
        command.upgrade(bad_cfg, "head")

    # Legacy 0094 upgrade path: drop all 0095 indexes, record prior indexes, upgrade to head.
    legacy = tmp_path / "legacy.sqlite3"
    command.upgrade(_alembic_config(legacy), "0094_generation_run_takes")
    with closing(sqlite3.connect(legacy)) as conn:
        for index_name, _table_name, _cols in EXPECTED_0095_INDEXES:
            conn.execute(f'DROP INDEX IF EXISTS "{index_name}"')
        conn.commit()
    assert len(_unindexed_foreign_keys(legacy)) == len(EXPECTED_0095_INDEXES)

    pre_indexes = _all_explicit_indexes(legacy)
    upgrade_database(legacy)
    assert _unindexed_foreign_keys(legacy) == []

    # Verify every pre-existing index remained intact.
    upgraded_indexes = _all_explicit_indexes(legacy)
    for table_name, names in pre_indexes.items():
        assert names <= upgraded_indexes[table_name]


def test_0095_downgrade_and_idempotent_reupgrade_preserve_rows_and_prior_indexes(
    tmp_path: Path,
) -> None:
    env = _bootstrap_workspace(tmp_path / "data", segment_count=2)
    database: Database = env["database"]
    paths: DataPaths = env["paths"]
    session_id: str = env["session_id"]

    try:
        with database.immediate_session() as session:
            artifact, _ = _make_artifact(session, paths=paths, session_id=session_id, role="source")
            session.flush()
            wf = WorkflowRun(session_id=session_id, preset="audiobook", status="completed")
            session.add(wf)
            session.flush()
            src = SourceRecord(
                session_id=session_id,
                kind="text",
                display_name="source.txt",
                artifact_id=artifact.id,
            )
            asm = OutputAssembly(
                session_id=session_id,
                artifact_id=artifact.id,
                status="completed",
            )
            exp = ExportRecord(
                session_id=session_id,
                artifact_id=artifact.id,
                status="completed",
            )
            session.add_all([src, asm, exp])
            session.flush()
            saved_ids = (artifact.id, wf.id, src.id, asm.id, exp.id)
    finally:
        database.dispose()

    db_path = paths.database
    indexes_at_head = _all_explicit_indexes(db_path)
    expected_new_by_table: dict[str, set[str]] = {}
    for index_name, table_name, _cols in EXPECTED_0095_INDEXES:
        expected_new_by_table.setdefault(table_name, set()).add(index_name)

    cfg = _alembic_config(db_path)
    command.downgrade(cfg, "0095_foreign_key_indexes")
    indexes_at_0095 = _all_explicit_indexes(db_path)
    command.downgrade(cfg, "0094_generation_run_takes")
    indexes_at_0094 = _all_explicit_indexes(db_path)
    # Going below 0094 also undoes upstream's line, which drops the table its 0097 made.
    assert set(indexes_at_0095) - set(indexes_at_0094) == {"translation_branch_holds"}
    del indexes_at_0095["translation_branch_holds"]
    for table_name, names_0095 in indexes_at_0095.items():
        removed = expected_new_by_table.get(table_name, set())
        assert indexes_at_0094[table_name] == names_0095 - removed
    assert len(_unindexed_foreign_keys(db_path)) == len(EXPECTED_0095_INDEXES)

    # Re-upgrade twice (once normally, once after stamping back to 0094 to prove idempotency).
    command.upgrade(cfg, "head")
    assert _unindexed_foreign_keys(db_path) == []
    assert _all_explicit_indexes(db_path) == indexes_at_head

    command.stamp(cfg, "0094_generation_run_takes")
    command.upgrade(cfg, "head")
    assert _unindexed_foreign_keys(db_path) == []
    assert _all_explicit_indexes(db_path) == indexes_at_head

    # All rows survive downgrade + double re-upgrade untouched.
    reopened = Database(db_path)
    try:
        with reopened.session() as session:
            artifact_id, wf_id, src_id, asm_id, exp_id = saved_ids
            assert session.get(Artifact, artifact_id) is not None
            assert session.get(WorkflowRun, wf_id) is not None
            assert session.get(SourceRecord, src_id) is not None
            assert session.get(OutputAssembly, asm_id) is not None
            assert session.get(ExportRecord, exp_id) is not None
    finally:
        reopened.dispose()


# ---------------------------------------------------------------------------
# R3: Bulk descendant invalidation
# ---------------------------------------------------------------------------


def test_mark_descendants_stale_many_handles_diamonds_cycles_states_and_batches(
    tmp_path: Path, monkeypatch
) -> None:
    env = _bootstrap_workspace(tmp_path / "data", segment_count=1)
    database: Database = env["database"]
    artifacts_service: ArtifactService = env["artifacts"]
    paths: DataPaths = env["paths"]
    session_id: str = env["session_id"]

    try:
        with database.immediate_session() as session:
            def mk(state: str = "current") -> str:
                art, _ = _make_artifact(
                    session, paths=paths, session_id=session_id, role="derived", state=state
                )
                return art.id

            # Multiple roots + shared diamond + multi-hop chain:
            # r1 -> d -> leaf; r2 -> d; r1 -> hop1 -> hop2
            r1, r2, d, leaf, hop1, hop2 = mk(), mk(), mk(), mk(), mk(), mk()
            # Cycle back to root: c1 -> c2 -> c1
            c1, c2 = mk(), mk()
            # Cycle among descendants: r3 -> x -> y -> x
            r3, x, y = mk(), mk(), mk()
            # Non-current intermediates still traverse to current descendants,
            # while non-current nodes themselves keep their state.
            r4, deleted_mid, after_deleted = mk(), mk("deleted"), mk()
            r5, stale_mid, after_stale = mk(), mk("stale"), mk()
            # Unrelated current artifact stays untouched.
            unrelated = mk()

            session.flush()
            session.add_all(
                [
                    ArtifactEdge(parent_artifact_id=r1, child_artifact_id=d),
                    ArtifactEdge(parent_artifact_id=r2, child_artifact_id=d),
                    ArtifactEdge(parent_artifact_id=d, child_artifact_id=leaf),
                    ArtifactEdge(parent_artifact_id=r1, child_artifact_id=hop1),
                    ArtifactEdge(parent_artifact_id=hop1, child_artifact_id=hop2),
                    ArtifactEdge(parent_artifact_id=c1, child_artifact_id=c2),
                    ArtifactEdge(parent_artifact_id=c2, child_artifact_id=c1),
                    ArtifactEdge(parent_artifact_id=r3, child_artifact_id=x),
                    ArtifactEdge(parent_artifact_id=x, child_artifact_id=y),
                    ArtifactEdge(parent_artifact_id=y, child_artifact_id=x),
                    ArtifactEdge(parent_artifact_id=r4, child_artifact_id=deleted_mid),
                    ArtifactEdge(parent_artifact_id=deleted_mid, child_artifact_id=after_deleted),
                    ArtifactEdge(parent_artifact_id=r5, child_artifact_id=stale_mid),
                    ArtifactEdge(parent_artifact_id=stale_mid, child_artifact_id=after_stale),
                ]
            )

        with database.immediate_session() as session:
            ArtifactService._mark_descendants_stale_many(
                session, [r1, r2, c1, r3, r4, r5]
            )

        with database.session() as session:
            states = {
                art_id: session.get(Artifact, art_id).state
                for art_id in (
                    r1, r2, d, leaf, hop1, hop2,
                    c1, c2, r3, x, y,
                    r4, deleted_mid, after_deleted,
                    r5, stale_mid, after_stale,
                    unrelated,
                )
            }
        # Roots without incoming edges stay current.
        assert states[r1] == "current"
        assert states[r2] == "current"
        assert states[r3] == "current"
        assert states[r4] == "current"
        assert states[r5] == "current"
        assert states[unrelated] == "current"
        # Reachable current descendants (and cycle-targeted root c1) become stale.
        for node in (d, leaf, hop1, hop2, c1, c2, x, y, after_deleted, after_stale):
            assert states[node] == "stale"
        # Non-current nodes stay unchanged.
        assert states[deleted_mid] == "deleted"
        assert states[stale_mid] == "stale"

        # Unknown root still raises KeyError from invalidate_descendants().
        with pytest.raises(KeyError):
            artifacts_service.invalidate_descendants("no-such-artifact")

        # Scaling check: 5 roots vs 80 roots (depth 2) run identical SQL counts within 1 batch.
        def _measure_invalidation(root_count: int) -> int:
            with database.immediate_session() as session:
                roots = []
                children = []
                for _ in range(root_count):
                    r, _ = _make_artifact(session, paths=paths, session_id=session_id, role="r")
                    c, _ = _make_artifact(session, paths=paths, session_id=session_id, role="c")
                    roots.append(r.id)
                    children.append(c.id)
                session.flush()
                session.add_all(
                    [
                        ArtifactEdge(parent_artifact_id=r_id, child_artifact_id=c_id)
                        for r_id, c_id in zip(roots, children, strict=True)
                    ]
                )
            with _count_sql(database.engine) as sql:
                with database.immediate_session() as session:
                    ArtifactService._mark_descendants_stale_many(session, roots)
            with database.session() as session:
                stale_count = session.scalars(
                    select(Artifact.id).where(
                        Artifact.id.in_(children), Artifact.state == "stale"
                    )
                ).all()
                assert len(stale_count) == root_count
            return sql["total"]

        assert _measure_invalidation(5) == _measure_invalidation(80)

        # Multi-batch verification with small chunk size.
        from pandrator.web import artifacts as artifacts_module

        monkeypatch.setattr(artifacts_module, "_SQLITE_ID_BATCH_SIZE", 7)
        _measure_invalidation(25)
    finally:
        database.dispose()


# ---------------------------------------------------------------------------
# R3: Batched run deletion at scale + safety guards + edge cases
# ---------------------------------------------------------------------------


def _seed_two_runs_for_scaling(
    env: dict[str, Any], *, segment_count: int
) -> tuple[str, list[str], list[str], list[str], list[Path], list[str]]:
    database: Database = env["database"]
    paths: DataPaths = env["paths"]
    session_id: str = env["session_id"]
    revision_id: str = env["revision_id"]
    segment_ids: list[str] = env["segment_ids"][:segment_count]

    t0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    prior_take_ids: list[str] = []
    deactivated_take_ids: list[str] = []
    descendant_ids: list[str] = []
    deleted_files: list[Path] = []
    deleted_artifact_ids: list[str] = []

    with database.immediate_session() as session:
        prior_run = GenerationRun(
            session_id=session_id,
            plan_revision_id=revision_id,
            sequence_number=1,
            operation="generate",
            status="completed",
            settings_snapshot_json={},
        )
        target_run = GenerationRun(
            session_id=session_id,
            plan_revision_id=revision_id,
            sequence_number=2,
            operation="generate",
            status="completed",
            settings_snapshot_json={},
        )
        session.add_all([prior_run, target_run])
        session.flush()
        target_run_id = target_run.id

        for idx, segment_id in enumerate(segment_ids):
            older_art, _ = _make_artifact(
                session, paths=paths, session_id=session_id, write_file=False
            )
            old_art, _ = _make_artifact(
                session, paths=paths, session_id=session_id, write_file=False
            )
            new_art, new_path = _make_artifact(
                session, paths=paths, session_id=session_id, write_file=True
            )
            derived_art, _ = _make_artifact(
                session, paths=paths, session_id=session_id, role="derived", write_file=False
            )
            session.flush()
            deleted_artifact_ids.append(new_art.id)
            deleted_files.append(new_path)
            descendant_ids.append(derived_art.id)

            # Older take already marked is_active=True must be deactivated in batch
            # when the newer remaining take (old_take) wins fallback.
            older_active_loser = AudioTake(
                generation_segment_id=segment_id,
                generation_run_id=prior_run.id,
                artifact_id=older_art.id,
                status="completed",
                is_active=True,
                created_at=t0 - timedelta(seconds=30),
            )
            old_take = AudioTake(
                generation_segment_id=segment_id,
                generation_run_id=prior_run.id,
                artifact_id=old_art.id,
                status="completed",
                is_active=False,
                created_at=t0,
            )
            session.add_all([older_active_loser, old_take])
            if idx == 0:
                # Newer failed take with artifact_id=None and is_active=True must be deactivated.
                session.add(
                    AudioTake(
                        generation_segment_id=segment_id,
                        generation_run_id=prior_run.id,
                        artifact_id=None,
                        status="failed",
                        is_active=True,
                        created_at=t0 + timedelta(seconds=30),
                    )
                )
            new_take = AudioTake(
                generation_segment_id=segment_id,
                generation_run_id=target_run_id,
                artifact_id=new_art.id,
                status="completed",
                is_active=True,
                created_at=t0 + timedelta(seconds=60),
            )
            session.add(new_take)
            session.add(
                ArtifactEdge(
                    parent_artifact_id=new_art.id,
                    child_artifact_id=derived_art.id,
                )
            )
            session.flush()
            prior_take_ids.append(old_take.id)
            deactivated_take_ids.append(older_active_loser.id)

    return (
        target_run_id,
        prior_take_ids,
        deactivated_take_ids,
        descendant_ids,
        deleted_files,
        deleted_artifact_ids,
    )


def test_delete_run_sql_count_is_constant_from_10_to_120_segments(tmp_path: Path) -> None:
    counts_by_n: dict[int, int] = {}
    for n in (10, 120):
        env = _bootstrap_workspace(tmp_path / f"scale-{n}", segment_count=n)
        database: Database = env["database"]
        generation = env["generation"]
        try:
            (
                run_id,
                prior_take_ids,
                deactivated_take_ids,
                descendant_ids,
                deleted_files,
                deleted_artifact_ids,
            ) = _seed_two_runs_for_scaling(env, segment_count=n)
            with _count_sql(database.engine) as sql:
                result = generation.delete_run(run_id)
            assert result == {"id": run_id, "status": "deleted"}
            counts_by_n[n] = sql["total"]

            for file_path in deleted_files:
                assert not file_path.exists()
            with database.session() as session:
                assert session.get(GenerationRun, run_id) is None
                assert (
                    session.scalars(
                        select(AudioTake.id).where(AudioTake.generation_run_id == run_id)
                    ).all()
                    == []
                )
                assert (
                    session.scalars(
                        select(Artifact.id).where(Artifact.id.in_(deleted_artifact_ids))
                    ).all()
                    == []
                )
                stale_descendants = session.scalars(
                    select(Artifact.id).where(
                        Artifact.id.in_(descendant_ids), Artifact.state == "stale"
                    )
                ).all()
                assert len(stale_descendants) == n
                reactivated = session.scalars(
                    select(AudioTake.id).where(
                        AudioTake.id.in_(prior_take_ids), AudioTake.is_active.is_(True)
                    )
                ).all()
                assert set(reactivated) == set(prior_take_ids)
                still_active_losers = session.scalars(
                    select(AudioTake.id).where(
                        AudioTake.id.in_(deactivated_take_ids), AudioTake.is_active.is_(True)
                    )
                ).all()
                assert still_active_losers == []
                # Failed take (artifact_id is None) on segment 0 must be deactivated.
                failed_active = session.scalars(
                    select(AudioTake.id).where(
                        AudioTake.artifact_id.is_(None), AudioTake.is_active.is_(True)
                    )
                ).all()
                assert failed_active == []
        finally:
            database.dispose()

    assert counts_by_n[10] == counts_by_n[120]


def test_delete_run_preserves_carried_takes_and_shared_artifacts(tmp_path: Path) -> None:
    env = _bootstrap_workspace(tmp_path / "carried", segment_count=4)
    database: Database = env["database"]
    generation = env["generation"]
    paths: DataPaths = env["paths"]
    session_id: str = env["session_id"]
    rev1_id: str = env["revision_id"]
    seg_later, seg_other_run, seg_both, seg_shared = env["segment_ids"]

    t0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    try:
        with database.immediate_session() as session:
            rev1 = session.get(GenerationPlanRevision, rev1_id)
            assert rev1 is not None
            rev2 = GenerationPlanRevision(
                plan_id=rev1.plan_id,
                parent_revision_id=rev1.id,
                revision_number=rev1.revision_number + 1,
                settings_json={},
                operation_json={},
                content_hash="rev2-hash",
            )
            session.add(rev2)
            session.flush()
            # Later revision lists seg_later and seg_both.
            session.execute(
                insert(generation_revision_blocks_table),
                [
                    {"revision_id": rev2.id, "block_id": seg_later, "ordinal": 0, "removed": False},
                    {"revision_id": rev2.id, "block_id": seg_both, "ordinal": 1, "removed": False},
                ],
            )
            target_run = GenerationRun(
                session_id=session_id,
                plan_revision_id=rev1.id,
                sequence_number=1,
                operation="generate",
                status="completed",
                settings_snapshot_json={},
            )
            other_run = GenerationRun(
                session_id=session_id,
                plan_revision_id=rev1.id,
                sequence_number=2,
                operation="generate",
                status="completed",
                settings_snapshot_json={},
            )
            session.add_all([target_run, other_run])
            session.flush()

            art_later, path_later = _make_artifact(
                session, paths=paths, session_id=session_id, write_file=True
            )
            art_other, path_other = _make_artifact(
                session, paths=paths, session_id=session_id, write_file=True
            )
            art_both_carried, path_both_carried = _make_artifact(
                session, paths=paths, session_id=session_id, write_file=True
            )
            art_shared, path_shared = _make_artifact(
                session, paths=paths, session_id=session_id, write_file=True
            )
            art_asm_shared, path_asm_shared = _make_artifact(
                session, paths=paths, session_id=session_id, role="output_assembly", write_file=True
            )
            session.flush()

            # 1) Carried via later revision.
            take_later = AudioTake(
                generation_segment_id=seg_later,
                generation_run_id=target_run.id,
                artifact_id=art_later.id,
                status="completed",
                is_active=True,
                created_at=t0,
            )
            # 2) Carried via generation_run_takes from other_run.
            take_other = AudioTake(
                generation_segment_id=seg_other_run,
                generation_run_id=target_run.id,
                artifact_id=art_other.id,
                status="completed",
                is_active=True,
                created_at=t0,
            )
            # 3) Segment with BOTH a carried take (completed) AND a deleted take (failed, active).
            take_both_carried = AudioTake(
                generation_segment_id=seg_both,
                generation_run_id=target_run.id,
                artifact_id=art_both_carried.id,
                status="completed",
                is_active=False,
                created_at=t0,
            )
            take_both_deleted = AudioTake(
                generation_segment_id=seg_both,
                generation_run_id=target_run.id,
                artifact_id=None,
                status="failed",
                is_active=True,
                created_at=t0 + timedelta(seconds=10),
            )
            # 4) Artifact shared with another run's take (not carried, take deleted, artifact kept).
            take_shared_target = AudioTake(
                generation_segment_id=seg_shared,
                generation_run_id=target_run.id,
                artifact_id=art_shared.id,
                status="completed",
                is_active=True,
                created_at=t0 + timedelta(seconds=20),
            )
            take_shared_other = AudioTake(
                generation_segment_id=seg_shared,
                generation_run_id=other_run.id,
                artifact_id=art_shared.id,
                status="completed",
                is_active=False,
                created_at=t0,
            )
            # 5) Assembly artifact shared with an outside assembly.
            asm_target = OutputAssembly(
                session_id=session_id,
                generation_run_id=target_run.id,
                artifact_id=art_asm_shared.id,
                status="completed",
            )
            asm_other = OutputAssembly(
                session_id=session_id,
                generation_run_id=other_run.id,
                artifact_id=art_asm_shared.id,
                status="completed",
            )
            session.add_all(
                [
                    take_later,
                    take_other,
                    take_both_carried,
                    take_both_deleted,
                    take_shared_target,
                    take_shared_other,
                    asm_target,
                    asm_other,
                ]
            )
            session.flush()
            session.execute(
                insert(generation_run_takes_table),
                [
                    {
                        "run_id": other_run.id,
                        "block_id": seg_other_run,
                        "take_id": take_other.id,
                    }
                ],
            )
            ids = {
                "target_run": target_run.id,
                "take_later": take_later.id,
                "take_other": take_other.id,
                "take_both_carried": take_both_carried.id,
                "take_both_deleted": take_both_deleted.id,
                "take_shared_target": take_shared_target.id,
                "take_shared_other": take_shared_other.id,
                "art_later": art_later.id,
                "art_other": art_other.id,
                "art_both_carried": art_both_carried.id,
                "art_shared": art_shared.id,
                "art_asm_shared": art_asm_shared.id,
                "asm_target": asm_target.id,
                "asm_other": asm_other.id,
            }

        generation.delete_run(ids["target_run"])

        # All carried and shared artifact files stay on disk.
        for kept_path in (
            path_later,
            path_other,
            path_both_carried,
            path_shared,
            path_asm_shared,
        ):
            assert kept_path.exists()

        with database.session() as session:
            # Carried takes kept with generation_run_id = None.
            for key in ("take_later", "take_other", "take_both_carried"):
                kept_take = session.get(AudioTake, ids[key])
                assert kept_take is not None
                assert kept_take.generation_run_id is None
            # Deleted takes removed.
            assert session.get(AudioTake, ids["take_both_deleted"]) is None
            assert session.get(AudioTake, ids["take_shared_target"]) is None
            # Active take fallback activates carried take on seg_both and other run's take on seg_shared.
            assert session.get(AudioTake, ids["take_both_carried"]).is_active is True
            assert session.get(AudioTake, ids["take_shared_other"]).is_active is True
            # Carried & shared artifacts preserved in DB.
            for art_key in (
                "art_later",
                "art_other",
                "art_both_carried",
                "art_shared",
                "art_asm_shared",
            ):
                assert session.get(Artifact, ids[art_key]) is not None
            # Target assembly deleted; outside assembly preserved.
            assert session.get(OutputAssembly, ids["asm_target"]) is None
            assert session.get(OutputAssembly, ids["asm_other"]) is not None
    finally:
        database.dispose()


def test_delete_run_grouped_children_jobs_and_active_guards(tmp_path: Path) -> None:
    env = _bootstrap_workspace(tmp_path / "grouped", segment_count=2)
    database: Database = env["database"]
    generation = env["generation"]
    session_id: str = env["session_id"]
    revision_id: str = env["revision_id"]

    try:
        with pytest.raises(KeyError):
            generation.delete_run("missing-run-id")

        with database.immediate_session() as session:
            ownership = resolve_artifact_ownership(session, session_id=session_id)

            def mk_job(status: str = "completed") -> Job:
                job = Job(
                    kind="generation",
                    workspace_id=ownership.workspace_id,
                    project_id=ownership.project_id,
                    session_id=session_id,
                    status=status,
                )
                session.add(job)
                return job

            active_job = mk_job("running")
            exclusive_child_job = mk_job("completed")
            shared_child_job = mk_job("completed")
            active_child_job = mk_job("queued")
            session.flush()

            # Active run refusal.
            running_run = GenerationRun(
                session_id=session_id,
                plan_revision_id=revision_id,
                sequence_number=1,
                operation="generate",
                status="running",
                settings_snapshot_json={},
            )
            # Completed run with active job refusal.
            busy_job_run = GenerationRun(
                session_id=session_id,
                plan_revision_id=revision_id,
                sequence_number=2,
                operation="generate",
                status="completed",
                job_id=active_job.id,
                settings_snapshot_json={},
            )
            # Outside run sharing shared_child_job.
            outside_run = GenerationRun(
                session_id=session_id,
                plan_revision_id=revision_id,
                sequence_number=3,
                operation="generate",
                status="completed",
                job_id=shared_child_job.id,
                settings_snapshot_json={},
            )
            # Root output run with an output-owned child (exclusive job)
            # and a second output-owned child (shared job) and a repair child (active job initially).
            root_run = GenerationRun(
                session_id=session_id,
                plan_revision_id=revision_id,
                sequence_number=4,
                operation="generate",
                status="completed",
                settings_snapshot_json={},
            )
            session.add_all([running_run, busy_job_run, outside_run, root_run])
            session.flush()

            base_revision = session.get(GenerationPlanRevision, revision_id)
            assert base_revision is not None
            repair_revision = GenerationPlanRevision(
                plan_id=base_revision.plan_id,
                parent_revision_id=base_revision.id,
                revision_number=base_revision.revision_number + 1,
                settings_json={},
                operation_json={
                    "reason": EARLY_REPAIR_REASON,
                    "source_generation_run_id": root_run.id,
                },
                content_hash="repair-rev-hash",
            )
            session.add(repair_revision)
            session.flush()

            owned_child_exclusive = GenerationRun(
                session_id=session_id,
                plan_revision_id=revision_id,
                output_generation_run_id=root_run.id,
                sequence_number=5,
                operation="regenerate",
                status="completed",
                job_id=exclusive_child_job.id,
                settings_snapshot_json={},
            )
            owned_child_shared = GenerationRun(
                session_id=session_id,
                plan_revision_id=revision_id,
                output_generation_run_id=root_run.id,
                sequence_number=6,
                operation="regenerate",
                status="completed",
                job_id=shared_child_job.id,
                settings_snapshot_json={},
            )
            repair_child = GenerationRun(
                session_id=session_id,
                plan_revision_id=repair_revision.id,
                source_generation_run_id=root_run.id,
                sequence_number=7,
                operation="generate",
                status="completed",
                job_id=active_child_job.id,
                settings_snapshot_json={EARLY_REPAIR_MARKER_KEY: root_run.id},
            )
            session.add_all([owned_child_exclusive, owned_child_shared, repair_child])
            session.flush()
            # Also attach an output-owned child beneath the repair child to exercise
            # flushing output-owned children before non-output-owned repair children.
            repair_owned_child = GenerationRun(
                session_id=session_id,
                plan_revision_id=repair_revision.id,
                output_generation_run_id=repair_child.id,
                sequence_number=8,
                operation="regenerate",
                status="completed",
                settings_snapshot_json={},
            )
            session.add(repair_owned_child)
            session.flush()

            ids = {
                "running_run": running_run.id,
                "busy_job_run": busy_job_run.id,
                "outside_run": outside_run.id,
                "root_run": root_run.id,
                "owned_child_exclusive": owned_child_exclusive.id,
                "owned_child_shared": owned_child_shared.id,
                "repair_child": repair_child.id,
                "repair_owned_child": repair_owned_child.id,
                "exclusive_child_job": exclusive_child_job.id,
                "shared_child_job": shared_child_job.id,
                "active_child_job": active_child_job.id,
            }

        with pytest.raises(ValueError, match="Stop or cancel this run before deleting it."):
            generation.delete_run(ids["running_run"])
        with pytest.raises(ValueError, match="Wait for this run's job to stop before deleting it."):
            generation.delete_run(ids["busy_job_run"])

        # While owned_child_exclusive is running, deleting root_run is blocked.
        with database.immediate_session() as session:
            session.get(GenerationRun, ids["owned_child_exclusive"]).status = "running"
        with pytest.raises(
            ValueError, match="Stop or cancel grouped regeneration before deleting its output run."
        ):
            generation.delete_run(ids["root_run"])

        # Restore owned_child_exclusive to completed; active_child_job on repair_child itself blocks deletion.
        with database.immediate_session() as session:
            session.get(GenerationRun, ids["owned_child_exclusive"]).status = "completed"
        with pytest.raises(
            ValueError, match="Stop or cancel grouped regeneration before deleting its output run."
        ):
            generation.delete_run(ids["root_run"])

        # Complete active_child_job so repair_child and the whole group can be deleted.
        with database.immediate_session() as session:
            session.get(Job, ids["active_child_job"]).status = "completed"

        result = generation.delete_run(ids["root_run"])
        assert result == {"id": ids["root_run"], "status": "deleted"}

        with database.session() as session:
            assert session.get(GenerationRun, ids["root_run"]) is None
            assert session.get(GenerationRun, ids["owned_child_exclusive"]) is None
            assert session.get(GenerationRun, ids["owned_child_shared"]) is None
            assert session.get(GenerationRun, ids["repair_child"]) is None
            assert session.get(GenerationRun, ids["repair_owned_child"]) is None
            # Exclusive child jobs deleted; shared child job preserved for outside_run.
            assert session.get(Job, ids["exclusive_child_job"]) is None
            assert session.get(Job, ids["active_child_job"]) is None
            assert session.get(Job, ids["shared_child_job"]) is not None
            assert session.get(GenerationRun, ids["outside_run"]) is not None
    finally:
        database.dispose()


def test_delete_run_multi_batch_tiebreak_and_http_route(
    tmp_path: Path, monkeypatch
) -> None:
    from pandrator.web import artifacts as artifacts_module
    from pandrator.web import workspace as workspace_module

    # Force multi-chunk execution across every chunked loop in workspace.py and artifacts.py.
    monkeypatch.setattr(workspace_module, "_SQLITE_ID_BATCH_SIZE", 7)
    monkeypatch.setattr(artifacts_module, "_SQLITE_ID_BATCH_SIZE", 7)

    env = _bootstrap_workspace(tmp_path / "multibatch", segment_count=25)
    database: Database = env["database"]
    client = env["client"]
    headers = env["headers"]
    paths: DataPaths = env["paths"]
    session_id: str = env["session_id"]
    segment_ids: list[str] = env["segment_ids"]

    try:
        (
            run_id,
            prior_take_ids,
            deactivated_take_ids,
            descendant_ids,
            deleted_files,
            deleted_artifact_ids,
        ) = _seed_two_runs_for_scaling(env, segment_count=23)

        # Segment 23: equal-created_at tie-break picks higher id (id DESC) and deactivates lower id.
        # Segment 24: only remaining take has artifact_id=None and is_active=True -> deactivated.
        t_tie = datetime(2026, 12, 1, 13, 0, tzinfo=UTC)
        with database.immediate_session() as session:
            prior_run = session.scalar(
                select(GenerationRun).where(
                    GenerationRun.session_id == session_id,
                    GenerationRun.id != run_id,
                )
            )
            assert prior_run is not None
            art_a, _ = _make_artifact(session, paths=paths, session_id=session_id)
            art_b, _ = _make_artifact(session, paths=paths, session_id=session_id)
            art_del_tie, _ = _make_artifact(session, paths=paths, session_id=session_id)
            art_del_none, _ = _make_artifact(session, paths=paths, session_id=session_id)
            session.flush()
            deleted_artifact_ids.extend([art_del_tie.id, art_del_none.id])

            tie_low = AudioTake(
                id="00000000-0000-0000-0000-000000000001",
                generation_segment_id=segment_ids[23],
                generation_run_id=prior_run.id,
                artifact_id=art_a.id,
                status="completed",
                is_active=True,
                created_at=t_tie,
            )
            tie_high = AudioTake(
                id="ffffffff-ffff-ffff-ffff-ffffffffffff",
                generation_segment_id=segment_ids[23],
                generation_run_id=prior_run.id,
                artifact_id=art_b.id,
                status="completed",
                is_active=False,
                created_at=t_tie,
            )
            del_tie = AudioTake(
                generation_segment_id=segment_ids[23],
                generation_run_id=run_id,
                artifact_id=art_del_tie.id,
                status="completed",
                is_active=True,
                created_at=t_tie + timedelta(seconds=10),
            )
            only_null_art = AudioTake(
                generation_segment_id=segment_ids[24],
                generation_run_id=prior_run.id,
                artifact_id=None,
                status="failed",
                is_active=True,
                created_at=t_tie,
            )
            del_none = AudioTake(
                generation_segment_id=segment_ids[24],
                generation_run_id=run_id,
                artifact_id=art_del_none.id,
                status="completed",
                is_active=True,
                created_at=t_tie + timedelta(seconds=10),
            )
            session.add_all([tie_low, tie_high, del_tie, only_null_art, del_none])
            session.flush()
            only_null_id = only_null_art.id

        # Delete via user-facing HTTP endpoint to verify route + multi-batch service end-to-end.
        response = client.delete(
            f"/api/v1/generation-runs/{run_id}",
            headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
        )
        assert response.status_code == 204

        for file_path in deleted_files:
            assert not file_path.exists()
        with database.session() as session:
            assert session.get(GenerationRun, run_id) is None
            assert (
                session.scalars(
                    select(Artifact.id).where(Artifact.id.in_(deleted_artifact_ids))
                ).all()
                == []
            )
            stale_descendants = session.scalars(
                select(Artifact.id).where(
                    Artifact.id.in_(descendant_ids), Artifact.state == "stale"
                )
            ).all()
            assert len(stale_descendants) == 23
            reactivated = session.scalars(
                select(AudioTake.id).where(
                    AudioTake.id.in_(prior_take_ids), AudioTake.is_active.is_(True)
                )
            ).all()
            assert set(reactivated) == set(prior_take_ids)
            still_active_losers = session.scalars(
                select(AudioTake.id).where(
                    AudioTake.id.in_(deactivated_take_ids), AudioTake.is_active.is_(True)
                )
            ).all()
            assert still_active_losers == []
            assert session.get(AudioTake, "ffffffff-ffff-ffff-ffff-ffffffffffff").is_active is True
            assert session.get(AudioTake, "00000000-0000-0000-0000-000000000001").is_active is False
            assert session.get(AudioTake, only_null_id).is_active is False
    finally:
        database.dispose()
