import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path

from alembic import command
from alembic.config import Config

from pandrator.runtime import DataPaths
from pandrator.web.artifacts import ArtifactService
from pandrator.web.database import (
    SCHEMA_HEAD,
    Database,
    sqlite_url,
    upgrade_database,
)
from pandrator.web.job_identity import job_creation_ownership
from pandrator.web.jobs import JobQueue
from pandrator.web.models import (
    Artifact,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    Job,
    SessionSetting,
    SessionSource,
    SourceAsset,
    utcnow,
)
from pandrator.web.outcome_plans import OutcomePlanService
from pandrator.web.projects.artifact_identity import resolve_artifact_ownership
from pandrator.web.sessions import SessionService
from pandrator.web.subtitle_sources import adopt_subtitle_source_in_session
from pandrator.web.workflow_stages import _latest_jobs_by_kind
from pandrator.web.workflows import WorkflowService
from tests.support.phase0 import (
    benchmark_generation_assembly,
    benchmark_workflow_snapshot,
)


class WebDatabaseEfficiencyTests(unittest.TestCase):
    def measure_workflow(self, artifact_count: int, job_count: int) -> dict:
        with tempfile.TemporaryDirectory() as directory:
            paths = DataPaths.from_value(directory).ensure()
            upgrade_database(paths.database)
            database = Database(paths.database)
            try:
                return benchmark_workflow_snapshot(
                    database,
                    artifact_count=artifact_count,
                    job_count=job_count,
                )
            finally:
                database.dispose()

    def measure_assembly(
        self,
        segment_count: int,
        *,
        run_scoped: bool = False,
    ) -> dict:
        with tempfile.TemporaryDirectory() as directory:
            paths = DataPaths.from_value(directory).ensure()
            upgrade_database(paths.database)
            database = Database(paths.database)
            try:
                return benchmark_generation_assembly(
                    paths,
                    database,
                    segment_count=segment_count,
                    run_scoped=run_scoped,
                )
            finally:
                database.dispose()

    def test_workflow_query_and_load_counts_do_not_scale_with_history(self):
        small = self.measure_workflow(10, 10)
        large = self.measure_workflow(1000, 4000)

        self.assertEqual(small["select_count"], large["select_count"])
        # Workspace ownership adds five fixed reads to the prior 16-query
        # workflow budget. Equality above still rejects history-dependent SQL.
        self.assertLessEqual(large["select_count"], 21)
        self.assertLessEqual(large["orm_objects_loaded"], 50)
        self.assertLess(large["response_json_bytes"], 25_000)

    def test_external_attached_subtitle_origin_and_adopted_generation_revision(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = DataPaths.from_value(directory).ensure()
            upgrade_database(paths.database)
            database = Database(paths.database)
            try:
                record = SessionService(database).create(
                    "Attached translation source",
                    workflow_kind="voiceover",
                )
                source_path = paths.uploads / "attached-source.srt"
                source_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello.\n", encoding="utf-8")
                with database.session() as session:
                    source = ArtifactService(database, paths).register_in_session(
                        session, source_path,
                        session_id=None,
                        kind="srt",
                        role="upload",
                        metadata={
                            "original_filename": "attached-source.srt",
                        },
                    )
                    session.add(source)
                    session.flush()
                    asset = SourceAsset(
                        artifact_id=source.id,
                        workspace_id=source.workspace_id,
                        display_name="attached-source.srt",
                        kind="srt",
                    )
                    session.add(asset)
                    session.flush()
                    session.add_all(
                        [
                            SessionSource(
                                session_id=record.id,
                                source_asset_id=asset.id,
                                role="primary",
                                is_current=True,
                            ),
                            SessionSetting(
                                session_id=record.id,
                                section="translation",
                                value_json={"source_artifact_id": source.id},
                            ),
                        ]
                    )

                outcomes = OutcomePlanService(database)
                current = outcomes.get(record.id)
                value = current["value"]
                value["inputs"] = {
                    **value.get("inputs", {}),
                    "translation": "correction",
                    "generation": "source",
                }
                value["transformations"] = {
                    **value.get("transformations", {}),
                    "translation": True,
                    "generate_audio": True,
                }
                outcomes.update(record.id, current["revision"], value)

                # Before registration the UI still identifies the attached
                # source, but correctly blocks work without a timed revision.
                before = WorkflowService(database, JobQueue(database)).snapshot(record.id)
                before_stages = {stage["key"]: stage for stage in before["stages"]}
                self.assertEqual("unavailable", before_stages["translate"]["status"])
                self.assertTrue(before["subtitle_source"]["adoption_required"])
                attached = before_stages["generate_audio"]["resolved_input"]
                self.assertEqual(source.id, attached["artifact_id"])
                self.assertEqual("attached", attached["origin"])
                with database.session() as session:
                    adopted = adopt_subtitle_source_in_session(
                        session, ArtifactService(database, paths), record.id, source.id
                    )
                stages = WorkflowService(database, JobQueue(database)).snapshot(
                    record.id
                )["stages"]
                by_key = {stage["key"]: stage for stage in stages}
                self.assertEqual("ready", by_key["translate"]["status"])
                self.assertEqual(
                    {
                        "artifact_id": adopted["artifact_id"],
                        "role": "transcription",
                        "stage_key": "transcribe",
                        "version": None,
                        "label": "Transcription",
                        "origin": "stage",
                        "selection_stage": "transcribe",
                        "selected_artifact_id": adopted["artifact_id"],
                    },
                    by_key["generate_audio"]["resolved_input"],
                )
            finally:
                database.dispose()

    def test_generation_run_job_is_loaded_when_not_latest_for_its_kind(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = DataPaths.from_value(directory).ensure()
            upgrade_database(paths.database)
            database = Database(paths.database)
            try:
                record = SessionService(database).create(
                    "Generation metrics",
                    workflow_kind="voiceover",
                )
                started = utcnow()
                with database.session() as session:
                    artifact_owner = resolve_artifact_ownership(session, session_id=record.id)
                    job_owner = job_creation_ownership(session, session_id=record.id)
                    source = Artifact(
                        workspace_id=artifact_owner.workspace_id,
                        project_id=artifact_owner.project_id,
                        session_id=record.id,
                        kind="srt",
                        role="upload",
                        relative_path="sessions/generation-metrics/source.srt",
                        metadata_json={"original_filename": "source.srt"},
                    )
                    older_job = Job(
                        workspace_id=job_owner.workspace_id,
                        project_id=job_owner.project_id,
                        kind="workflow.continue",
                        session_id=record.id,
                        status="succeeded",
                        created_at=started,
                        started_at=started,
                        finished_at=started + timedelta(seconds=7),
                    )
                    newer_job = Job(
                        workspace_id=job_owner.workspace_id,
                        project_id=job_owner.project_id,
                        kind="workflow.continue",
                        session_id=record.id,
                        status="succeeded",
                        created_at=started + timedelta(hours=1),
                        started_at=started + timedelta(hours=1),
                        finished_at=started + timedelta(hours=1, seconds=99),
                    )
                    session.add_all([source, older_job, newer_job])
                    session.flush()
                    plan = GenerationPlan(session_id=record.id)
                    session.add(plan)
                    session.flush()
                    revision = GenerationPlanRevision(
                        plan_id=plan.id,
                        revision_number=1,
                        settings_json={},
                        content_hash="generation-metrics",
                    )
                    session.add(revision)
                    session.flush()
                    plan.active_revision_id = revision.id
                    session.add(
                        GenerationRun(
                            session_id=record.id,
                            plan_revision_id=revision.id,
                            job_id=older_job.id,
                            sequence_number=1,
                            status="completed",
                            settings_snapshot_json={
                                "source_artifact_id": source.id,
                            },
                        )
                    )

                outcomes = OutcomePlanService(database)
                current = outcomes.get(record.id)
                value = current["value"]
                value["inputs"] = {
                    **value.get("inputs", {}),
                    "generation": "source",
                }
                value["transformations"] = {
                    **value.get("transformations", {}),
                    "generate_audio": True,
                }
                outcomes.update(record.id, current["revision"], value)

                generation = next(
                    stage
                    for stage in WorkflowService(database, JobQueue(database)).snapshot(
                        record.id
                    )["stages"]
                    if stage["key"] == "generate_audio"
                )
                self.assertEqual(newer_job.id, generation["job_id"])
                self.assertEqual(
                    7.0,
                    generation["run_metrics"]["duration_seconds"],
                )
            finally:
                database.dispose()

    def test_latest_jobs_include_ids_remains_scoped_to_the_session(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = DataPaths.from_value(directory).ensure()
            upgrade_database(paths.database)
            database = Database(paths.database)
            try:
                first = SessionService(database).create("First session")
                second = SessionService(database).create("Second session")
                with database.session() as session:
                    first_owner = job_creation_ownership(session, session_id=first.id)
                    second_owner = job_creation_ownership(session, session_id=second.id)
                    first_job = Job(
                        workspace_id=first_owner.workspace_id,
                        project_id=first_owner.project_id,
                        kind="workflow.continue",
                        session_id=first.id,
                        status="succeeded",
                    )
                    second_job = Job(
                        workspace_id=second_owner.workspace_id,
                        project_id=second_owner.project_id,
                        kind="workflow.continue",
                        session_id=second.id,
                        status="succeeded",
                    )
                    session.add_all([first_job, second_job])
                    session.flush()
                    jobs = _latest_jobs_by_kind(
                        session,
                        first.id,
                        {"workflow.continue"},
                        include_ids={first_job.id, second_job.id},
                    )

                self.assertEqual([first_job.id], [job.id for job in jobs])
            finally:
                database.dispose()

    def test_assembly_select_count_does_not_scale_with_segments(self):
        small = self.measure_assembly(3)
        large = self.measure_assembly(100)

        self.assertEqual(small["select_count"], large["select_count"])
        # Measured floor: 62 SELECTs at both 3 and 100 segments (slope 0).
        # Eight authorization phases re-prove current ownership at five fixed
        # session/project/workspace reads each; the remaining reads hydrate the
        # assembly input once. Budget leaves fixed headroom only, so any
        # per-segment query still fails.
        self.assertLessEqual(large["select_count"], 70)
        self.assertLessEqual(large["selects_per_segment"], 0.70)

        small_run = self.measure_assembly(3, run_scoped=True)
        large_run = self.measure_assembly(100, run_scoped=True)
        self.assertEqual(
            small_run["select_count"],
            large_run["select_count"],
        )
        # Run-bound take selection loads segments, takes and artifacts in
        # batches. Measured floor: 72 SELECTs at both 3 and 100 segments
        # (slope 0); ten authorization phases add two fixed proofs over the
        # default path. Headroom stays fixed, not per segment.
        self.assertLessEqual(large_run["select_count"], 80)
        self.assertLessEqual(large_run["selects_per_segment"], 0.80)

    def test_representative_query_plans_use_covering_indexes_without_temp_sorts(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "plans.sqlite3"
            upgrade_database(database_path)
            queries = {
                "latest_jobs": (
                    """
                    SELECT id FROM (
                        SELECT id,
                               row_number() OVER (
                                   PARTITION BY kind
                                   ORDER BY created_at DESC, id DESC
                               ) AS rank
                        FROM jobs
                        WHERE session_id = ?
                          AND kind IN (
                              'source.clean',
                              'text.prepare',
                              'workflow.continue'
                          )
                    )
                    WHERE rank = 1
                    """,
                    ("session",),
                    "idx_jobs_session_kind_created",
                ),
                "artifact_history": (
                    """
                    SELECT id FROM (
                        SELECT id,
                               role,
                               row_number() OVER (
                                   PARTITION BY role
                                   ORDER BY created_at DESC, id DESC
                               ) AS rank
                        FROM artifacts
                        WHERE session_id = ?
                          AND role IN (
                              'clean_text',
                              'prepared_text',
                              'tts_optimized'
                          )
                    )
                    WHERE rank <= 10
                    """,
                    ("session",),
                    "idx_artifacts_session_role_created",
                ),
                "active_takes": (
                    """
                    SELECT id FROM (
                        SELECT audio_takes.id,
                               row_number() OVER (
                                   PARTITION BY generation_segment_id
                                   ORDER BY audio_takes.created_at DESC,
                                            audio_takes.id DESC
                               ) AS rank
                        FROM audio_takes
                        JOIN generation_revision_blocks
                          ON generation_revision_blocks.block_id =
                             audio_takes.generation_segment_id
                        WHERE generation_revision_blocks.revision_id = ?
                          AND generation_revision_blocks.removed = 0
                          AND audio_takes.is_active = 1
                          AND audio_takes.status = 'completed'
                    )
                    WHERE rank = 1
                    """,
                    ("revision",),
                    "idx_audio_takes_active_status_segment_created",
                ),
                "job_claim": (
                    """
                    SELECT id
                    FROM jobs
                    WHERE status = 'queued'
                      AND attempts < max_attempts
                    ORDER BY created_at ASC
                    LIMIT 1
                    """,
                    (),
                    "idx_jobs_status_created",
                ),
                "edge_parents": (
                    """
                    SELECT parent_artifact_id
                    FROM artifact_edges
                    WHERE child_artifact_id = ?
                    """,
                    ("artifact",),
                    "idx_artifact_edges_child_parent",
                ),
                "idle_jobs": (
                    """
                    SELECT id
                    FROM jobs
                    WHERE session_id = ?
                      AND status IN ('running', 'cancel_requested', 'queued')
                    LIMIT 1
                    """,
                    ("session",),
                    "idx_jobs_session_status_id",
                ),
                "idle_generation_runs": (
                    """
                    SELECT id
                    FROM generation_runs
                    WHERE session_id = ?
                      AND status IN (
                          'running',
                          'pausing',
                          'cancel_requested',
                          'queued'
                      )
                    LIMIT 1
                    """,
                    ("session",),
                    "idx_generation_runs_session_status_id",
                ),
            }
            with closing(sqlite3.connect(database_path)) as connection:
                for name, (statement, parameters, index_name) in queries.items():
                    details = [
                        row[3]
                        for row in connection.execute(
                            f"EXPLAIN QUERY PLAN {statement}",
                            parameters,
                        )
                    ]
                    self.assertTrue(
                        any(index_name in detail for detail in details),
                        f"{name} did not use {index_name}: {details}",
                    )
                    self.assertFalse(
                        any("TEMP B-TREE" in detail for detail in details),
                        f"{name} used a temporary sort: {details}",
                    )

    def test_0099_indexes_migration_models_and_restart_safety(self):
        from pandrator.web.database import create_database_engine
        from pandrator.web.models import Base

        names = (
            "idx_generation_plan_revisions_history",
            "idx_jobs_session_status_id",
            "idx_generation_runs_session_status_id",
        )
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "indexes.sqlite3"
            upgrade_database(database_path)
            self.assertEqual(SCHEMA_HEAD, "0100_job_quick")

            def index_sql(path: Path) -> dict[str, str]:
                with closing(sqlite3.connect(path)) as connection:
                    return {
                        name: connection.execute(
                            "SELECT sql FROM sqlite_master "
                            "WHERE type = 'index' AND name = ?",
                            (name,),
                        ).fetchone()[0]
                        for name in names
                    }

            migrated = index_sql(database_path)
            self.assertTrue(all(migrated.values()))

            config = Config()
            config.set_main_option(
                "script_location",
                str(Path(__file__).parents[1] / "pandrator" / "web" / "migrations"),
            )
            config.set_main_option("sqlalchemy.url", sqlite_url(database_path))
            command.downgrade(config, "0098_artifact_list_indexes")
            with closing(sqlite3.connect(database_path)) as connection:
                remaining = connection.execute(
                    "SELECT name FROM sqlite_master "
                    f"WHERE type = 'index' AND name IN ({', '.join('?' for _ in names)})",
                    names,
                ).fetchall()
                self.assertEqual(remaining, [])
                # An index left behind by an interrupted upgrade is accepted.
                connection.execute(
                    "CREATE INDEX idx_jobs_session_status_id "
                    "ON jobs (session_id, status, id)"
                )
                connection.commit()
            upgrade_database(database_path)
            self.assertEqual(index_sql(database_path), migrated)

            metadata_path = Path(directory) / "metadata.sqlite3"
            metadata_engine = create_database_engine(metadata_path)
            try:
                Base.metadata.create_all(metadata_engine)
            finally:
                metadata_engine.dispose()
            self.assertEqual(index_sql(metadata_path), migrated)

    def test_0100_quick_column_leaves_existing_jobs_long_and_can_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "quick.sqlite3"
            upgrade_database(database_path)
            config = Config()
            config.set_main_option(
                "script_location",
                str(Path(__file__).parents[1] / "pandrator" / "web" / "migrations"),
            )
            config.set_main_option("sqlalchemy.url", sqlite_url(database_path))
            command.downgrade(config, "0099_speech_plan_status_indexes")

            def columns() -> dict[str, tuple]:
                with closing(sqlite3.connect(database_path)) as connection:
                    return {
                        row[1]: row[2:]
                        for row in connection.execute("PRAGMA table_info(jobs)")
                    }

            self.assertNotIn("quick", columns())
            upgrade_database(database_path)
            added = columns()["quick"]
            self.assertEqual(added[1:3], (1, "0"))
            # A column left by an interrupted upgrade is accepted.
            with closing(sqlite3.connect(database_path)) as connection:
                connection.execute(
                    "UPDATE alembic_version SET version_num = '0099_speech_plan_status_indexes'"
                )
                connection.commit()
            upgrade_database(database_path)
            self.assertEqual(columns()["quick"], added)

    def test_index_migration_completes_on_large_existing_tables(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "migration.sqlite3"
            upgrade_database(database_path)
            config = Config()
            config.set_main_option(
                "script_location",
                str(Path(__file__).parents[1] / "pandrator" / "web" / "migrations"),
            )
            config.set_main_option("sqlalchemy.url", sqlite_url(database_path))
            command.downgrade(config, "0020_capability_snapshots")

            count = 20_000
            timestamp = "2026-01-01 00:00:00"
            with closing(sqlite3.connect(database_path)) as connection:
                connection.executemany(
                    """
                    INSERT INTO jobs (
                        id, kind, status, payload_json, resource_keys_json,
                        progress, lease_generation, attempts, max_attempts,
                        created_at, updated_at
                    )
                    VALUES (?, ?, 'succeeded', '{}', '[]', 1.0, 0, 1, 1, ?, ?)
                    """,
                    (
                        (
                            f"job-{index:08d}",
                            f"kind-{index % 8}",
                            timestamp,
                            timestamp,
                        )
                        for index in range(count)
                    ),
                )
                connection.executemany(
                    """
                    INSERT INTO artifacts (
                        id, kind, role, relative_path, state, metadata_json,
                        created_at, updated_at
                    )
                    VALUES (?, 'text', ?, ?, 'stale', '{}', ?, ?)
                    """,
                    (
                        (
                            f"artifact-{index:08d}",
                            f"role-{index % 8}",
                            f"migration/artifact-{index:08d}.txt",
                            timestamp,
                            timestamp,
                        )
                        for index in range(count)
                    ),
                )
                connection.commit()

            started = time.perf_counter()
            upgrade_database(database_path)
            elapsed = time.perf_counter() - started

            with closing(sqlite3.connect(database_path)) as connection:
                self.assertEqual(
                    SCHEMA_HEAD,
                    connection.execute(
                        "SELECT version_num FROM alembic_version"
                    ).fetchone()[0],
                )
            self.assertLess(elapsed, 30.0)


if __name__ == "__main__":
    unittest.main()
