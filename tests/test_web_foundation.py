import hashlib
import io
import json
import logging
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from unittest import mock

from alembic import command
from alembic.config import Config
from sqlalchemy import MetaData, Table, event, func, select

from pandrator.runtime import DataPaths, PathBoundaryError
from pandrator.web.api import create_app
from pandrator.web.auth import (
    AuthService,
    BootstrapTokenStore,
)
from pandrator.web.database import SCHEMA_HEAD, Database, sqlite_url, upgrade_database
from pandrator.web.jobs import JobQueue, Worker, noop_handler
from pandrator.web.legacy_migration import import_legacy_data
from pandrator.web.models import (
    AgentRun,
    Artifact,
    AudioTake,
    Document,
    DocumentRevision,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    GenerationSegment,
    GenerationSegmentRevision,
    Job,
    JobEvent,
    ProviderModel,
    Segment,
    SessionRecord,
    SessionSetting,
    SessionSource,
    SourceAsset,
    SourceRecord,
    utcnow,
)
from pandrator.web.projects.artifact_identity import resolve_artifact_ownership
from pandrator.web.projects.identity import create_session_project
from pandrator.web.sessions import SessionService
from tests.web_test_support import prepare_web_test_data_root


class DataPathsTests(unittest.TestCase):
    def test_managed_paths_are_independent_of_working_directory_and_contained(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = DataPaths.from_value(directory).ensure()
            previous = os.getcwd()
            try:
                os.chdir(Path(directory).parent)
                self.assertEqual(
                    paths.managed_path("sessions/example"),
                    Path(directory).resolve() / "sessions" / "example",
                )
            finally:
                os.chdir(previous)

            with self.assertRaises(PathBoundaryError):
                paths.managed_path("../escape.txt")

    def test_external_paths_require_an_allowlisted_root(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            tempfile.TemporaryDirectory() as other,
        ):
            source = Path(directory) / "source.txt"
            source.write_text("hello", encoding="utf-8")
            paths = DataPaths.from_value(other).ensure()
            self.assertEqual(
                paths.allowed_external_path(source, [directory]), source.resolve()
            )
            with self.assertRaises(PathBoundaryError):
                paths.allowed_external_path(source, [other])


class SchemaUpgradeTests(unittest.TestCase):
    def test_legacy_api_tokens_gain_compatible_admin_scopes(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "pandrator.sqlite3"
            upgrade_database(database_path)
            config = Config()
            config.set_main_option(
                "script_location",
                str(Path(__file__).parents[1] / "pandrator" / "web" / "migrations"),
            )
            config.set_main_option(
                "sqlalchemy.url",
                sqlite_url(database_path),
            )
            command.downgrade(config, "0022_source_asset_backfill")
            raw = "pan_legacy_compatible_token"
            token_id = "11111111-1111-4111-8111-111111111111"
            with closing(sqlite3.connect(database_path)) as connection:
                connection.execute(
                    """
                    INSERT INTO api_tokens (
                        id, label, token_hash, token_prefix, created_at,
                        last_used_at, revoked_at
                    ) VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP, NULL, NULL)
                    """,
                    (
                        token_id,
                        "Legacy token",
                        hashlib.sha256(raw.encode()).hexdigest(),
                        raw[:12],
                    ),
                )
                connection.commit()

            upgrade_database(database_path)

            with closing(sqlite3.connect(database_path)) as connection:
                row = connection.execute(
                    """
                    SELECT subject, scopes_json, principal_kind, created_by
                    FROM api_tokens WHERE id = ?
                    """,
                    (token_id,),
                ).fetchone()
            self.assertEqual(f"api-token:{token_id}", row[0])
            legacy_scopes = frozenset(
                {
                    "app.read",
                    "app.write",
                    "app.run",
                    "app.cancel",
                    "app.credentials.read",
                    "app.credentials.write",
                    "manager.read",
                    "manager.runtime",
                    "manager.mutate",
                    "app.admin",
                }
            )
            self.assertEqual(legacy_scopes, frozenset(json.loads(row[1])))
            self.assertEqual("api_token", row[2])
            self.assertEqual("legacy-migration", row[3])

            database = Database(database_path)
            try:
                principal = AuthService(database).resolve_api_token(
                    raw,
                    network_zone="loopback",
                    target_instance_id="current-instance",
                )
                self.assertIsNotNone(principal)
                self.assertTrue(principal.has_scope("app.admin"))
                self.assertFalse(principal.has_scope("app.workspaces.enroll"))
            finally:
                database.dispose()

    def test_existing_web_preview_database_upgrades_from_previous_head(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "pandrator.sqlite3"
            upgrade_database(database_path)
            config = Config()
            config.set_main_option(
                "script_location",
                str(Path(__file__).parents[1] / "pandrator" / "web" / "migrations"),
            )
            config.set_main_option("sqlalchemy.url", sqlite_url(database_path))
            command.downgrade(config, "0003_parity_workspace")
            with closing(sqlite3.connect(database_path)) as connection:
                self.assertEqual(
                    "0003_parity_workspace",
                    connection.execute(
                        "SELECT version_num FROM alembic_version"
                    ).fetchone()[0],
                )
                self.assertNotIn(
                    "job_id",
                    [
                        row[1]
                        for row in connection.execute(
                            "PRAGMA table_info(output_assemblies)"
                        )
                    ],
                )
                self.assertNotIn(
                    "source_text_artifact_id",
                    [
                        row[1]
                        for row in connection.execute(
                            "PRAGMA table_info(training_runs)"
                        )
                    ],
                )
            upgrade_database(database_path)
            with closing(sqlite3.connect(database_path)) as connection:
                self.assertEqual(
                    SCHEMA_HEAD,
                    connection.execute(
                        "SELECT version_num FROM alembic_version"
                    ).fetchone()[0],
                )
                self.assertIn(
                    "job_id",
                    [
                        row[1]
                        for row in connection.execute(
                            "PRAGMA table_info(output_assemblies)"
                        )
                    ],
                )
                self.assertIn(
                    "source_text_artifact_id",
                    [
                        row[1]
                        for row in connection.execute(
                            "PRAGMA table_info(training_runs)"
                        )
                    ],
                )
                self.assertIn(
                    "resume_source_on_completion",
                    [
                        row[1]
                        for row in connection.execute(
                            "PRAGMA table_info(generation_runs)"
                        )
                    ],
                )
                output_owner_column = next(
                    row for row in connection.execute("PRAGMA table_info(generation_runs)")
                    if row[1] == "output_generation_run_id"
                )
                self.assertEqual(0, output_owner_column[3])
                self.assertTrue(any(
                    row[2] == "generation_runs" and row[3] == "output_generation_run_id" and row[6] == "CASCADE"
                    for row in connection.execute("PRAGMA foreign_key_list(generation_runs)")
                ))
                self.assertIn(
                    "node_kind",
                    [
                        row[1]
                        for row in connection.execute(
                            "PRAGMA table_info(generation_segments)"
                        )
                    ],
                )
                self.assertIn(
                    "paragraph_break_after",
                    [
                        row[1]
                        for row in connection.execute(
                            "PRAGMA table_info(generation_segments)"
                        )
                    ],
                )
                self.assertIn(
                    "voice",
                    [
                        row[1]
                        for row in connection.execute(
                            "PRAGMA table_info(generation_segments)"
                        )
                    ],
                )
                self.assertIn(
                    "speaker",
                    [
                        row[1]
                        for row in connection.execute(
                            "PRAGMA table_info(generation_segments)"
                        )
                    ],
                )
                self.assertIn(
                    "speech_plan_json",
                    [
                        row[1]
                        for row in connection.execute(
                            "PRAGMA table_info(generation_segments)"
                        )
                    ],
                )
                self.assertIn(
                    "alignment_group",
                    [
                        row[1]
                        for row in connection.execute(
                            "PRAGMA table_info(generation_revision_blocks)"
                        )
                    ],
                )
                self.assertIn(
                    "node_kind",
                    [
                        row[1]
                        for row in connection.execute(
                            "PRAGMA table_info(generation_segment_revisions)"
                        )
                    ],
                )
                self.assertIn(
                    "paragraph_break_after",
                    [
                        row[1]
                        for row in connection.execute(
                            "PRAGMA table_info(generation_segment_revisions)"
                        )
                    ],
                )
                self.assertIn(
                    "voice",
                    [
                        row[1]
                        for row in connection.execute(
                            "PRAGMA table_info(generation_segment_revisions)"
                        )
                    ],
                )
                self.assertIn(
                    "speaker",
                    [
                        row[1]
                        for row in connection.execute(
                            "PRAGMA table_info(generation_segment_revisions)"
                        )
                    ],
                )
                self.assertIn(
                    "speech_plan_json",
                    [
                        row[1]
                        for row in connection.execute(
                            "PRAGMA table_info(generation_segment_revisions)"
                        )
                    ],
                )
                self.assertIn(
                    "alignment_group",
                    [
                        row[1]
                        for row in connection.execute(
                            "PRAGMA table_info(generation_segment_revisions)"
                        )
                    ],
                )
                self.assertIn(
                    "ix_generation_revision_blocks_block_id",
                    [
                        row[1]
                        for row in connection.execute(
                            "PRAGMA index_list(generation_revision_blocks)"
                        )
                    ],
                )
                self.assertIn(
                    "kind",
                    [
                        row[1]
                        for row in connection.execute("PRAGMA table_info(agent_runs)")
                    ],
                )
                self.assertIn(
                    "stored_credentials",
                    [
                        row[0]
                        for row in connection.execute(
                            "SELECT name FROM sqlite_master WHERE type = 'table'"
                        )
                    ],
                )
                self.assertIn(
                    "research_cache_entries",
                    [
                        row[0]
                        for row in connection.execute(
                            "SELECT name FROM sqlite_master WHERE type = 'table'"
                        )
                    ],
                )
                self.assertIn(
                    "pronunciation_entries",
                    [
                        row[0]
                        for row in connection.execute(
                            "SELECT name FROM sqlite_master WHERE type = 'table'"
                        )
                    ],
                )
                self.assertIn(
                    "source_language",
                    [
                        row[1]
                        for row in connection.execute("PRAGMA table_info(sessions)")
                    ],
                )
                self.assertIn(
                    "target_language",
                    [
                        row[1]
                        for row in connection.execute("PRAGMA table_info(sessions)")
                    ],
                )
                self.assertIn(
                    "is_active",
                    [
                        row[1]
                        for row in connection.execute(
                            "PRAGMA table_info(provider_models)"
                        )
                    ],
                )
                self.assertIn(
                    "session_stage_selections",
                    [
                        row[0]
                        for row in connection.execute(
                            "SELECT name FROM sqlite_master WHERE type = 'table'"
                        )
                    ],
                )
                self.assertIn(
                    "progress_detail",
                    [row[1] for row in connection.execute("PRAGMA table_info(jobs)")],
                )
                self.assertIn(
                    "lease_generation",
                    [row[1] for row in connection.execute("PRAGMA table_info(jobs)")],
                )
                self.assertIn(
                    "available_at",
                    [row[1] for row in connection.execute("PRAGMA table_info(jobs)")],
                )
                self.assertIn(
                    "lease_generation",
                    [
                        row[1]
                        for row in connection.execute(
                            "PRAGMA table_info(resource_claims)"
                        )
                    ],
                )
                self.assertIn(
                    "capability_snapshots",
                    [
                        row[0]
                        for row in connection.execute(
                            "SELECT name FROM sqlite_master WHERE type = 'table'"
                        )
                    ],
                )

    def test_generation_segment_count_index_fresh_and_populated_upgrade(self):
        # 0049 gave the single block table an index for progress counts. 0090
        # splits that table, and the counts then read the revision's list, so
        # the index is checked where 0049 leaves it and is gone at the head.
        index_name = "ix_generation_segments_revision_removed_status"
        target = "0049_segment_count_index"

        def index_names(connection):
            return {
                row[1]
                for row in connection.execute("PRAGMA index_list(generation_segments)")
            }

        def assert_index(connection):
            self.assertIn(index_name, index_names(connection))
            columns = [
                row[2]
                for row in connection.execute(f"PRAGMA index_info({index_name})")
            ]
            self.assertEqual(["plan_revision_id", "removed", "status"], columns)

        def version(connection):
            return connection.execute("SELECT version_num FROM alembic_version").fetchone()[0]

        migration_dir = Path(__file__).parents[1] / "pandrator" / "web" / "migrations"

        def config_for(database_path):
            config = Config()
            config.set_main_option("script_location", str(migration_dir))
            config.set_main_option("sqlalchemy.url", sqlite_url(database_path))
            return config

        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "fresh.sqlite3"
            command.upgrade(config_for(database_path), target)
            with closing(sqlite3.connect(database_path)) as connection:
                self.assertEqual(target, version(connection))
                assert_index(connection)
            upgrade_database(database_path)
            with closing(sqlite3.connect(database_path)) as connection:
                self.assertEqual(SCHEMA_HEAD, version(connection))
                self.assertNotIn(index_name, index_names(connection))

        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "previous-head.sqlite3"
            command.upgrade(config_for(database_path), "0048_voice_collections")
            database = Database(database_path)
            try:
                with database.session() as session:
                    session_record = SessionRecord(name="0048 segment fixture")
                    session.add(session_record)
                    session.flush()
                    plan = GenerationPlan(session_id=session_record.id)
                    session.add(plan)
                    session.flush()
                    plan_revision = GenerationPlanRevision(
                        plan_id=plan.id,
                        revision_number=1,
                        content_hash="0048-segment-fixture",
                    )
                    session.add(plan_revision)
                    session.flush()
                    plan.active_revision_id = plan_revision.id
                    revision_id = plan_revision.id
            finally:
                database.dispose()

            # The block class reads today's two tables, so rows of the single
            # block table of the time are written as that table had them.
            expected_rows = {}
            with closing(sqlite3.connect(database_path)) as connection:
                for ordinal, status, removed in ((1, "completed", False), (2, "ready", True)):
                    block_id = f"0048-block-{ordinal}"
                    text = f"Existing block {ordinal}"
                    connection.execute(
                        "INSERT INTO generation_segments (id, plan_revision_id, ordinal, "
                        "source_segment_ids_json, speech_block_provenance_json, node_kind, "
                        "paragraph_break_after, text, speech_plan_json, optimization_status, "
                        "optimization_reviewed, silence_after_ms, marked, removed, status, "
                        "revision, created_at, updated_at) VALUES (?, ?, ?, '[]', '{}', "
                        "'paragraph', 0, ?, '{}', 'not_requested', 0, 0, 0, ?, ?, 1, "
                        "'2026-01-01 00:00:00', '2026-01-01 00:00:00')",
                        (block_id, revision_id, ordinal, text, removed, status),
                    )
                    expected_rows[block_id] = (text, status, removed)
                connection.commit()
                self.assertEqual("0048_voice_collections", version(connection))
                # The historical base migration creates the table with this
                # index already. Remove it to model a database that was
                # actually upgraded through 0048 before 0049 introduced it.
                connection.execute(f"DROP INDEX IF EXISTS {index_name}")
                connection.commit()
                self.assertNotIn(index_name, index_names(connection))

            command.upgrade(config_for(database_path), target)
            with closing(sqlite3.connect(database_path)) as connection:
                self.assertEqual(target, version(connection))
                assert_index(connection)
                actual_rows = {
                    row[0]: (row[1], row[2], bool(row[3]))
                    for row in connection.execute(
                        "SELECT id, text, status, removed FROM generation_segments"
                    )
                }
                self.assertEqual(expected_rows, actual_rows)

            upgrade_database(database_path)
            with closing(sqlite3.connect(database_path)) as connection:
                self.assertEqual(SCHEMA_HEAD, version(connection))
                self.assertNotIn(index_name, index_names(connection))
                actual_rows = {
                    row[0]: (row[1], row[2], bool(row[3]))
                    for row in connection.execute(
                        "SELECT s.id, s.text, s.status, l.removed "
                        "FROM generation_revision_blocks AS l "
                        "JOIN generation_segments AS s ON s.id = l.block_id "
                        "WHERE l.revision_id = ?",
                        (revision_id,),
                    )
                }
                self.assertEqual(expected_rows, actual_rows)

    def test_populated_generation_graph_survives_0040_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "pandrator.sqlite3"
            upgrade_database(database_path)
            database = Database(database_path)
            try:
                with database.session() as session:
                    session_record = SessionRecord(name="Migration fixture")
                    create_session_project(session, session_record)
                    plan = GenerationPlan(session_id=session_record.id)
                    session.add(plan)
                    session.flush()
                    plan_revision = GenerationPlanRevision(
                        plan_id=plan.id,
                        revision_number=1,
                        content_hash="migration-fixture",
                    )
                    session.add(plan_revision)
                    session.flush()
                    plan.active_revision_id = plan_revision.id
                    segment = GenerationSegment(
                        plan_revision_id=plan_revision.id,
                        ordinal=1,
                        text="Existing speech block",
                    )
                    generation_run = GenerationRun(
                        session_id=session_record.id,
                        plan_revision_id=plan_revision.id,
                    )
                    session.add_all([segment, generation_run])
                    session.flush()
                    segment_revision = GenerationSegmentRevision(
                        generation_segment_id=segment.id,
                        revision=1,
                        text=segment.text,
                    )
                    audio_take = AudioTake(
                        generation_segment_id=segment.id,
                        generation_run_id=generation_run.id,
                    )
                    session.add_all([segment_revision, audio_take])
                    session.flush()
                    expected_ids = {
                        "plan_revision": plan_revision.id,
                        "generation_run": generation_run.id,
                        "segment": segment.id,
                        "segment_revision": segment_revision.id,
                        "audio_take": audio_take.id,
                    }
            finally:
                database.dispose()

            config = Config()
            config.set_main_option(
                "script_location",
                str(Path(__file__).parents[1] / "pandrator" / "web" / "migrations"),
            )
            config.set_main_option("sqlalchemy.url", sqlite_url(database_path))
            command.downgrade(config, "0039_subtitle_evidence_media_provenance")

            with closing(sqlite3.connect(database_path)) as connection:
                self.assertEqual(
                    "0039_subtitle_evidence_media_provenance",
                    connection.execute(
                        "SELECT version_num FROM alembic_version"
                    ).fetchone()[0],
                )
                self.assertEqual(
                    [], connection.execute("PRAGMA foreign_key_check").fetchall()
                )
                for table, expected_id in (
                    ("generation_plan_revisions", expected_ids["plan_revision"]),
                    ("generation_runs", expected_ids["generation_run"]),
                    ("generation_segments", expected_ids["segment"]),
                    (
                        "generation_segment_revisions",
                        expected_ids["segment_revision"],
                    ),
                    ("audio_takes", expected_ids["audio_take"]),
                ):
                    self.assertEqual(
                        expected_id,
                        connection.execute(
                            f"SELECT id FROM {table} WHERE id = ?", (expected_id,)
                        ).fetchone()[0],
                    )

            upgrade_database(database_path)

            with closing(sqlite3.connect(database_path)) as connection:
                self.assertEqual(
                    SCHEMA_HEAD,
                    connection.execute(
                        "SELECT version_num FROM alembic_version"
                    ).fetchone()[0],
                )
                self.assertEqual(
                    [], connection.execute("PRAGMA foreign_key_check").fetchall()
                )
                self.assertIn(
                    "parent_revision_id",
                    {
                        row[1]
                        for row in connection.execute(
                            "PRAGMA table_info(generation_plan_revisions)"
                        )
                    },
                )
                for table, expected_id in (
                    ("generation_plan_revisions", expected_ids["plan_revision"]),
                    ("generation_runs", expected_ids["generation_run"]),
                    ("generation_segments", expected_ids["segment"]),
                    (
                        "generation_segment_revisions",
                        expected_ids["segment_revision"],
                    ),
                    ("audio_takes", expected_ids["audio_take"]),
                ):
                    self.assertEqual(
                        expected_id,
                        connection.execute(
                            f"SELECT id FROM {table} WHERE id = ?", (expected_id,)
                        ).fetchone()[0],
                    )

    def test_segment_language_equal_to_plan_default_becomes_inherited(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "pandrator.sqlite3"
            upgrade_database(database_path)
            database = Database(database_path)
            with database.session() as session:
                workspace = SessionRecord(
                    name="Language migration", storage_key="language-migration"
                )
                create_session_project(session, workspace)
                plan = GenerationPlan(session_id=workspace.id)
                session.add(plan)
                session.flush()
                revision = GenerationPlanRevision(
                    plan_id=plan.id,
                    revision_number=1,
                    settings_json={"language": "en"},
                    content_hash="language-migration",
                )
                session.add(revision)
                session.flush()
                inherited = GenerationSegment(
                    plan_revision_id=revision.id,
                    ordinal=0,
                    text="Inherited.",
                    language="en",
                )
                overridden = GenerationSegment(
                    plan_revision_id=revision.id,
                    ordinal=1,
                    text="Overridden.",
                    language="pl",
                )
                session.add_all([inherited, overridden])
                session.flush()
                inherited_id, overridden_id = inherited.id, overridden.id
                plan.active_revision_id = revision.id
            database.dispose()

            config = Config()
            config.set_main_option(
                "script_location",
                str(Path(__file__).parents[1] / "pandrator" / "web" / "migrations"),
            )
            config.set_main_option("sqlalchemy.url", sqlite_url(database_path))
            command.downgrade(config, "0014_usage_event_links")
            upgrade_database(database_path)

            with closing(sqlite3.connect(database_path)) as connection:
                languages = dict(
                    connection.execute(
                        "SELECT id, language FROM generation_segments WHERE id IN (?, ?)",
                        (inherited_id, overridden_id),
                    )
                )
            self.assertIsNone(languages[inherited_id])
            self.assertEqual("pl", languages[overridden_id])

    def test_inline_tts_key_is_migrated_to_write_only_credential_table(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "pandrator.sqlite3"
            upgrade_database(database_path)
            config = Config()
            config.set_main_option(
                "script_location",
                str(Path(__file__).parents[1] / "pandrator" / "web" / "migrations"),
            )
            config.set_main_option("sqlalchemy.url", sqlite_url(database_path))
            command.downgrade(config, "0008_generation_paragraph_boundaries")
            secret = "legacy-speech-secret"
            with closing(sqlite3.connect(database_path)) as connection:
                connection.execute(
                    "INSERT OR REPLACE INTO app_settings (key, value_json, revision, updated_at) VALUES (?, ?, 1, CURRENT_TIMESTAMP)",
                    (
                        "services.tts",
                        json.dumps(
                            {
                                "provider_configs": [
                                    {"id": "openai", "api_key": secret}
                                ],
                                "deepl_api_key": "legacy-deepl-secret",
                            }
                        ),
                    ),
                )
                connection.commit()
            upgrade_database(database_path)
            with closing(sqlite3.connect(database_path)) as connection:
                stored = connection.execute(
                    "SELECT secret_value FROM stored_credentials WHERE key = 'shared:openai'"
                ).fetchone()
                stored_deepl = connection.execute(
                    "SELECT secret_value FROM stored_credentials WHERE key = 'aux:deepl'"
                ).fetchone()
                setting = connection.execute(
                    "SELECT settings.value_json FROM workspace_settings AS settings "
                    "JOIN workspaces ON workspaces.id = settings.workspace_id "
                    "JOIN users ON users.id = workspaces.personal_owner_user_id "
                    "WHERE settings.key = 'services.tts' AND workspaces.kind = 'personal' "
                    "AND users.legacy_subject = 'owner'"
                ).fetchone()
            self.assertEqual(secret, stored[0])
            self.assertEqual("legacy-deepl-secret", stored_deepl[0])
            self.assertNotIn(secret, setting[0])
            self.assertEqual(
                "db:shared:openai",
                json.loads(setting[0])["provider_configs"][0]["secret_ref"],
            )

    def test_legacy_sources_are_promoted_once_by_the_marked_migration(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "pandrator.sqlite3"
            upgrade_database(database_path)
            config = Config()
            config.set_main_option(
                "script_location",
                str(Path(__file__).parents[1] / "pandrator" / "web" / "migrations"),
            )
            config.set_main_option("sqlalchemy.url", sqlite_url(database_path))
            command.downgrade(config, "0021_query_path_indexes")

            database = Database(database_path)
            with database.session() as session:
                session_id = "legacy-source-session"
                # Reflect the downgraded schema so current ORM defaults stay out.
                legacy_sessions = Table(
                    "sessions", MetaData(), autoload_with=session.connection()
                )
                session.execute(
                    legacy_sessions.insert().values(
                        id=session_id,
                        name="Legacy source",
                        storage_key="legacy-source",
                        workflow_kind="audiobook",
                        source_language="auto",
                        workflow_preset="custom",
                        included_stages_json=[],
                        status="idle",
                        revision=1,
                        created_at=utcnow(),
                        updated_at=utcnow(),
                    )
                )
                legacy_artifacts = Table(
                    "artifacts", MetaData(), autoload_with=session.connection()
                )
                artifact_id = "legacy-source-artifact"
                session.execute(
                    legacy_artifacts.insert().values(
                        id=artifact_id,
                        session_id=session_id,
                        kind="text",
                        role="upload",
                        relative_path="uploads/legacy-source.txt",
                        mime_type="text/plain",
                        size_bytes=12,
                        content_hash="legacy-source-hash",
                        state="current",
                        metadata_json={},
                        created_at=utcnow(),
                        updated_at=utcnow(),
                    )
                )
                session.flush()
                source = SourceRecord(
                    session_id=session_id,
                    kind="text",
                    display_name="Legacy source.txt",
                    artifact_id=artifact_id,
                )
                session.add(source)
                session.flush()
                source_id = source.id
            database.dispose()

            upgrade_database(database_path)
            database = Database(database_path)
            with database.session() as session:
                asset = session.scalar(
                    select(SourceAsset).where(SourceAsset.artifact_id == artifact_id)
                )
                self.assertIsNotNone(asset)
                self.assertEqual("Legacy source.txt", asset.display_name)
                self.assertEqual(
                    source_id,
                    asset.metadata_json["legacy_source_id"],
                )
                attachment = session.scalar(
                    select(SessionSource).where(
                        SessionSource.session_id == session_id,
                        SessionSource.source_asset_id == asset.id,
                    )
                )
                self.assertIsNotNone(attachment)
                self.assertEqual("primary", attachment.role)
                counts_before = (
                    session.scalar(select(func.count()).select_from(SourceAsset)),
                    session.scalar(select(func.count()).select_from(SessionSource)),
                )
            database.dispose()

            upgrade_database(database_path)
            database = Database(database_path)
            with database.session() as session:
                counts_after = (
                    session.scalar(select(func.count()).select_from(SourceAsset)),
                    session.scalar(select(func.count()).select_from(SessionSource)),
                )
            database.dispose()
            self.assertEqual(counts_before, counts_after)


class LegacyMigrationTests(unittest.TestCase):
    def _legacy_fixture(self, root: Path):
        outputs = root / "Outputs" / "Legacy Book"
        outputs.mkdir(parents=True)
        (outputs / "session_config.json").write_text(
            json.dumps(
                {
                    "version": 2,
                    "state": {
                        "workflow": {
                            "workflow_kind": "voiceover",
                            "workflow_preset": "voiceover",
                            "included_stages": ["correct", "generate_audio"],
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        (outputs / "Legacy Book_sentences.json").write_text(
            json.dumps(
                [
                    {"sentence_number": "1", "original_sentence": "First sentence."},
                    {
                        "sentence_number": "2",
                        "processed_sentence": "Second sentence.",
                        "paragraph": "yes",
                    },
                ]
            ),
            encoding="utf-8",
        )
        (outputs / "preview.srt").write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf-8"
        )

        database_path = root / "pandrator_state.sqlite3"
        connection = sqlite3.connect(database_path)
        connection.executescript(
            """
            CREATE TABLE app_settings_current (
                singleton_id INTEGER PRIMARY KEY,
                payload_json TEXT NOT NULL
            );
            CREATE TABLE sessions (
                session_name TEXT PRIMARY KEY,
                session_path TEXT,
                status TEXT,
                dubbing_mode INTEGER,
                trashed_at TEXT
            );
            """
        )
        settings = {
            "llm": {
                "default_model": "openai/demo",
                "provider_configs": [
                    {
                        "provider": "openai",
                        "name": "OpenAI",
                        "api_key": "must-not-migrate",
                        "models": [
                            {
                                "id": "demo",
                                "default_temperature": 0,
                                "cached_input_cost_per_million": 0.1,
                            }
                        ],
                    }
                ],
            }
        }
        connection.execute(
            "INSERT INTO app_settings_current VALUES (1, ?)", (json.dumps(settings),)
        )
        connection.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, NULL)",
            ("Legacy Book", str(outputs), "idle", 1),
        )
        connection.commit()
        connection.close()
        return database_path

    def test_forward_import_creates_new_database_and_leaves_legacy_untouched(self):
        with tempfile.TemporaryDirectory(prefix="Pandrator migration ") as directory:
            root = Path(directory)
            legacy_database = self._legacy_fixture(root)
            legacy_before = legacy_database.read_bytes()
            paths = DataPaths.from_value(root)
            result = import_legacy_data(paths)

            self.assertEqual(result["status"], "complete")
            self.assertEqual(result["sessions"], 1)
            self.assertEqual(result["segments"], 2)
            self.assertEqual(legacy_database.read_bytes(), legacy_before)
            self.assertTrue(paths.database.is_file())
            self.assertTrue(paths.migration_marker.is_file())

            database = Database(paths.database)
            with database.session() as session:
                record = session.scalar(select(SessionRecord))
                self.assertEqual(record.name, "Legacy Book")
                self.assertEqual(record.workflow_kind, "voiceover")
                self.assertNotEqual(record.storage_key, record.name)
                self.assertEqual(
                    session.scalar(select(func.count()).select_from(Segment)), 2
                )
                generation_segments = list(
                    session.scalars(
                        select(GenerationSegment).order_by(GenerationSegment.ordinal)
                    ).all()
                )
                self.assertEqual(len(generation_segments), 2)
                self.assertFalse(generation_segments[0].paragraph_break_after)
                self.assertTrue(generation_segments[1].paragraph_break_after)
                model = session.scalar(select(ProviderModel))
                self.assertEqual(model.default_temperature, 0)
                self.assertTrue(model.is_default)
            database.dispose()

            marker = json.loads(paths.migration_marker.read_text(encoding="utf-8"))
            self.assertEqual(SCHEMA_HEAD, marker["web_schema"])
            self.assertEqual(1, marker["generation_promotion_version"])
            with (
                mock.patch(
                    "pandrator.web.legacy_migration._legacy_session_rows",
                    side_effect=AssertionError(
                        "completed imports must not rescan legacy sessions"
                    ),
                ),
                mock.patch(
                    "pandrator.web.legacy_migration._import_generation",
                    side_effect=AssertionError(
                        "completed imports must not re-promote generation data"
                    ),
                ),
            ):
                second = import_legacy_data(paths)
            self.assertEqual(second["completed_at"], result["completed_at"])


class DurableJobTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.database_path = prepare_web_test_data_root(self.temporary.name).database
        self.database = Database(self.database_path)
        self.sessions = SessionService(self.database)
        self.queue = JobQueue(self.database)

    def tearDown(self):
        self.database.dispose()
        self.temporary.cleanup()

    def test_worker_completes_job_and_records_events(self):
        job = self.queue.enqueue("noop", {"echo": "ready"})
        worker = Worker(self.queue, "worker-one", {"noop": noop_handler})
        self.assertTrue(worker.run_once())
        completed = self.queue.get(job.id)
        self.assertEqual(completed.status, "succeeded")
        self.assertEqual(completed.result_json["echo"], "ready")
        self.assertEqual(
            [event.event_type for event in self.queue.events_after()],
            ["job.queued", "job.started", "job.succeeded"],
        )

    def test_session_jobs_are_serialized_while_other_sessions_can_run(self):
        first_session = self.sessions.create("First")
        second_session = self.sessions.create("Second")
        first = self.queue.enqueue("noop", session_id=first_session.id)
        blocked = self.queue.enqueue("noop", session_id=first_session.id)
        available = self.queue.enqueue("noop", session_id=second_session.id)

        claimed_first = self.queue.claim("worker-one")
        claimed_second = self.queue.claim("worker-two")
        self.assertEqual(claimed_first.id, first.id)
        self.assertEqual(claimed_second.id, available.id)
        self.assertEqual(self.queue.get(blocked.id).status, "queued")

    def test_canceling_queued_job_is_terminal(self):
        job = self.queue.enqueue("noop")
        canceled = self.queue.request_cancel(job.id)
        self.assertEqual(canceled.status, "canceled")
        self.assertIsNone(self.queue.claim("worker"))

    def _generation_run(self, *, job_status="queued", run_status="queued"):
        workspace = self.sessions.create("Generation reconciliation")
        with self.database.session() as session:
            plan = GenerationPlan(session_id=workspace.id)
            session.add(plan)
            session.flush()
            revision = GenerationPlanRevision(
                plan_id=plan.id,
                revision_number=1,
                content_hash=f"reconciliation-{workspace.id}",
            )
            session.add(revision)
            session.flush()
            plan.active_revision_id = revision.id
            run = GenerationRun(
                session_id=workspace.id,
                plan_revision_id=revision.id,
                sequence_number=1,
                status=run_status,
                cancel_requested=run_status == "cancel_requested",
            )
            session.add(run)
            session.flush()
            run_id = run.id
        job = self.queue.enqueue(
            "generation.run",
            {"generation_run_id": run_id},
            session_id=workspace.id,
        )
        with self.database.session() as session:
            session.get(GenerationRun, run_id).job_id = job.id
            session.get(Job, job.id).status = job_status
        return run_id, job.id

    def test_canceling_running_job_waits_for_the_lease_owner(self):
        job = self.queue.enqueue("noop")
        claimed = self.queue.claim("worker")
        self.assertEqual(job.id, claimed.id)

        canceled = self.queue.request_cancel(job.id)

        self.assertEqual("cancel_requested", canceled.status)
        self.assertTrue(
            self.queue.should_cancel(
                job.id,
                "worker",
                lease_generation=claimed.lease_generation,
            )
        )
        self.assertTrue(
            self.queue.cancel_owned(
                job.id,
                "worker",
                lease_generation=claimed.lease_generation,
            )
        )
        self.assertEqual("canceled", self.queue.get(job.id).status)
        with self.assertRaises(RuntimeError):
            self.queue.complete(
                job.id,
                "worker",
                {"late": True},
                lease_generation=claimed.lease_generation,
            )

    def test_terminal_job_transition_updates_only_its_generation_run(self):
        failed_run_id, failed_job_id = self._generation_run(
            job_status="running",
            run_status="running",
        )
        other_run_id, _ = self._generation_run(run_status="running")
        with self.database.session() as session:
            failed_job = session.get(Job, failed_job_id)
            failed_job.lease_owner = "worker"
            failed_job.lease_generation = 3
            failed_job.lease_expires_at = utcnow() + timedelta(minutes=5)
            failed_job.attempts = failed_job.max_attempts

        self.assertTrue(
            self.queue.fail(
                failed_job_id,
                "worker",
                "synthetic",
                "Synthetic failure",
                lease_generation=3,
            )
        )

        with self.database.session() as session:
            self.assertEqual("failed", session.get(GenerationRun, failed_run_id).status)
            self.assertEqual("running", session.get(GenerationRun, other_run_id).status)

    def test_startup_repair_detects_terminal_and_missing_generation_jobs(self):
        failed_run_id, _ = self._generation_run(
            job_status="failed",
            run_status="running",
        )
        missing_run_id, _ = self._generation_run(run_status="cancel_requested")
        with self.database.session() as session:
            # The outer join also detects dangling non-NULL IDs in databases
            # restored while foreign-key checks were disabled.
            session.get(GenerationRun, missing_run_id).job_id = None

        self.queue.reconcile()

        with self.database.session() as session:
            self.assertEqual("failed", session.get(GenerationRun, failed_run_id).status)
            missing = session.get(GenerationRun, missing_run_id)
            self.assertEqual("canceled", missing.status)
            self.assertFalse(missing.cancel_requested)

    def test_worker_failure_updates_only_active_agent_runs_linked_after_claim(self):
        workspace = self.sessions.create("Agent run recovery")
        job = self.queue.enqueue("transform", session_id=workspace.id)
        claimed = self.queue.claim("agent-worker")
        with self.database.session() as session:
            active = AgentRun(
                kind="translation",
                session_id=workspace.id,
                job_id=job.id,
                status="running",
            )
            completed = AgentRun(
                kind="correction",
                session_id=workspace.id,
                job_id=job.id,
                status="completed",
            )
            session.add_all([active, completed])
            session.flush()
            active_id = active.id
            completed_id = completed.id

        worker = Worker(self.queue, "agent-worker")
        worker._update_agent_run_status(
            claimed,
            "failed",
            claimed.lease_generation,
        )

        with self.database.session() as session:
            self.assertEqual("failed", session.get(AgentRun, active_id).status)
            self.assertEqual("completed", session.get(AgentRun, completed_id).status)

    def test_expired_exhausted_job_is_not_left_running(self):
        job = self.queue.enqueue("noop", max_attempts=1)
        self.queue.claim("worker", lease_seconds=5)
        with self.database.session() as session:
            record = session.get(Job, job.id)
            record.lease_expires_at = utcnow() - timedelta(seconds=1)

        reconciled = self.queue.get(job.id)

        self.assertEqual("failed", reconciled.status)
        self.assertEqual("worker_lease_expired", reconciled.error_code)

    def test_worker_python_logs_are_available_in_job_timeline(self):
        def logged(_payload, _progress, _cancel_event):
            logging.getLogger("pandrator.test").info("provider retry detail")
            return {"ok": True}

        job = self.queue.enqueue("logged")
        Worker(self.queue, "worker-one", {"logged": logged}).run_once()

        captured = [
            event
            for event in self.queue.events_for(job.id)
            if event.event_type == "job.log"
        ]
        self.assertEqual(1, len(captured))
        self.assertEqual("INFO", captured[0].payload_json["level"])
        self.assertEqual("provider retry detail", captured[0].payload_json["message"])

    def test_worker_persists_latest_progress_detail(self):
        def reporting(_payload, progress, _cancel_event):
            progress(0.4, "Processed 4 of 10 units")
            return {"ok": True}

        job = self.queue.enqueue("reporting")
        Worker(self.queue, "worker-one", {"reporting": reporting}).run_once()

        completed = self.queue.get(job.id)
        self.assertEqual(1.0, completed.progress)
        self.assertEqual("Processed 4 of 10 units", completed.progress_detail)
        progress_events = [
            event
            for event in self.queue.events_for(job.id)
            if event.event_type == "job.progress"
        ]
        self.assertEqual(
            "Processed 4 of 10 units", progress_events[-1].payload_json["detail"]
        )

    def test_worker_fails_a_queued_legacy_generation_kind_without_a_handler(self):
        job = self.queue.enqueue(
            "dubbing.generate_audio",
            {"session_id": "legacy-session"},
        )
        Worker(self.queue, "worker-one", {"noop": noop_handler}).run_once()

        failed = self.queue.get(job.id)
        self.assertEqual("failed", failed.status)
        self.assertEqual("unknown_job_kind", failed.error_code)

    def test_generation_progress_invalidates_incremental_audio_takes(self):
        session_record = self.sessions.create("Incremental generation")
        job = self.queue.enqueue(
            "workflow.continue",
            {"generation_run_id": "run-one"},
            session_id=session_record.id,
        )
        claimed = self.queue.claim("worker-one")

        self.queue.heartbeat(
            job.id,
            "worker-one",
            lease_generation=claimed.lease_generation,
            progress=0.4,
            detail="Generated segment 4 of 10",
        )

        progress_event = next(
            event
            for event in reversed(self.queue.events_for(job.id))
            if event.event_type == "job.progress"
        )
        self.assertEqual(
            ["generation", "jobs"],
            progress_event.payload_json["changed_entities"],
        )

    def test_job_progress_does_not_move_backward(self):
        job = self.queue.enqueue("noop")
        claimed = self.queue.claim("worker-one")

        self.queue.heartbeat(
            job.id,
            "worker-one",
            lease_generation=claimed.lease_generation,
            progress=0.7,
            detail="Later unit",
        )
        self.queue.heartbeat(
            job.id,
            "worker-one",
            lease_generation=claimed.lease_generation,
            progress=0.4,
            detail="Delayed earlier unit",
        )

        current = self.queue.get(job.id)
        self.assertEqual(0.7, current.progress)
        self.assertEqual("Later unit", current.progress_detail)


class WebApiTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        prepare_web_test_data_root(self.temporary.name)
        self.bootstrap = BootstrapTokenStore()
        self.app = create_app(
            data_root=self.temporary.name, testing=True, bootstrap_tokens=self.bootstrap
        )
        self.client = self.app.test_client()
        # Start token lifetime after potentially slow app setup.
        self.token = self.bootstrap.issue()

    def tearDown(self):
        self.app.extensions["pandrator"]["database"].dispose()
        self.temporary.cleanup()

    def authenticate(self):
        response = self.client.post(
            "/api/v1/auth/bootstrap", json={"token": self.token}
        )
        self.assertEqual(response.status_code, 200)
        return response.get_json()["csrf_token"]

    def test_event_snapshot_captures_high_water_and_new_streams_do_not_replay(self):
        self.authenticate()
        queue = self.app.extensions["pandrator"]["jobs"]
        workspace = self.app.extensions["pandrator"]["sessions"].create(
            "Event snapshot"
        )
        queue.enqueue(
            "source.clean",
            {
                "source_artifact_id": "artifact-1",
                "api_key": "must-not-stream",
                "settings": {"token": "also-private"},
                "large_input": "chapter text " * 10000,
            },
            session_id=workspace.id,
        )
        with mock.patch(
            "pandrator.web.capabilities.probe_stable_capabilities",
            return_value={},
        ):
            snapshot_response = self.client.get("/api/v1/events/snapshot")
        self.assertEqual(200, snapshot_response.status_code)
        snapshot = snapshot_response.get_json()
        self.assertEqual(queue.event_bounds()["latest"], snapshot["cursor"])
        self.assertIn("sessions", snapshot)
        self.assertIn("jobs", snapshot)
        self.assertIn("capabilities", snapshot)

        with mock.patch(
            "pandrator.web.capabilities.probe_stable_capabilities",
            return_value={},
        ):
            compact_response = self.client.get("/api/v1/events/snapshot?view=compact")
        self.assertEqual(200, compact_response.status_code)
        compact = compact_response.get_json()
        self.assertEqual(snapshot["cursor"], compact["cursor"])
        self.assertEqual(snapshot["sessions"], compact["sessions"])
        full_jobs = snapshot["jobs"]["items"]
        self.assertTrue(full_jobs)
        self.assertEqual(
            [{key: value for key, value in job.items()
              if key not in {"payload_json", "result_json"}} for job in full_jobs],
            compact["jobs"]["items"],
        )
        self.assertLess(len(compact_response.data), len(snapshot_response.data) / 2)
        detail = self.client.get(f'/api/v1/jobs/{full_jobs[0]["id"]}').get_json()
        self.assertEqual(full_jobs[0]["payload_json"], detail["payload_json"])
        self.assertNotIn("must-not-stream", snapshot_response.data.decode())
        self.assertEqual(
            422, self.client.get("/api/v1/events/snapshot?view=typo").status_code
        )

        response = self.client.get("/api/v1/events", buffered=False)
        try:
            first_chunk = next(response.response).decode()
        finally:
            response.close()
        self.assertEqual(": heartbeat\n\n", first_chunk)

    def test_event_stream_honors_cursor_and_projects_scoped_payload(self):
        self.authenticate()
        queue = self.app.extensions["pandrator"]["jobs"]
        workspace = self.app.extensions["pandrator"]["sessions"].create("Scoped event")
        queue.enqueue(
            "source.clean",
            {
                "source_artifact_id": "artifact-1",
                "api_key": "must-not-stream",
                "settings": {"token": "also-private"},
            },
            session_id=workspace.id,
        )

        response = self.client.get("/api/v1/events?after=0", buffered=False)
        try:
            first_chunk = next(response.response).decode()
        finally:
            response.close()
        self.assertIn("event: job.queued", first_chunk)
        data_line = next(
            line for line in first_chunk.splitlines() if line.startswith("data: ")
        )
        payload = json.loads(data_line.removeprefix("data: "))
        self.assertEqual("source.clean", payload["job_kind"])
        self.assertEqual(workspace.id, payload["session_id"])
        self.assertEqual("artifact-1", payload["source_artifact_id"])
        self.assertEqual(["jobs", "sources", "workflow"], payload["changed_entities"])
        self.assertNotIn("api_key", payload)
        self.assertNotIn("settings", payload)
        self.assertNotIn("must-not-stream", first_chunk)

    def test_event_stream_resets_a_cursor_older_than_retention(self):
        self.authenticate()
        queue = self.app.extensions["pandrator"]["jobs"]
        queue.enqueue("first")
        queue.enqueue("second")
        database = self.app.extensions["pandrator"]["database"]
        with database.session() as db_session:
            oldest = db_session.scalar(
                select(JobEvent).order_by(JobEvent.id.asc()).limit(1)
            )
            db_session.delete(oldest)

        response = self.client.get("/api/v1/events?after=0", buffered=False)
        try:
            first_chunk = next(response.response).decode()
        finally:
            response.close()
        self.assertIn("event: stream.reset", first_chunk)
        self.assertIn('"reason": "cursor_expired"', first_chunk)

    def test_event_stream_that_has_had_its_time_asks_to_come_back_at_once(self):
        self.authenticate()
        with mock.patch("pandrator.web.api_routes.time") as clock:
            clock.monotonic.side_effect = [0.0, 1.0, 26.0]
            response = self.client.get("/api/v1/events", buffered=False)
            chunks = [chunk.decode() for chunk in response.response]
        self.assertEqual([": heartbeat\n\n", "retry: 500\n\n"], chunks)

    def test_event_stream_prefers_last_event_id_on_reconnect(self):
        self.authenticate()
        queue = self.app.extensions["pandrator"]["jobs"]
        queue.enqueue("first")
        latest = queue.event_bounds()["latest"]

        response = self.client.get(
            "/api/v1/events?after=0",
            headers={"Last-Event-ID": str(latest)},
            buffered=False,
        )
        try:
            first_chunk = next(response.response).decode()
        finally:
            response.close()
        self.assertEqual(": heartbeat\n\n", first_chunk)

    def test_global_event_stream_advances_past_logs_without_exposing_them(self):
        self.authenticate()
        queue = self.app.extensions["pandrator"]["jobs"]
        job = queue.enqueue("first")
        queued_cursor = queue.event_bounds()["latest"]
        queue.log(job.id, "INFO", "private worker detail")

        response = self.client.get(
            f"/api/v1/events?after={queued_cursor}",
            buffered=False,
        )
        try:
            first_chunk = next(response.response).decode()
        finally:
            response.close()
        self.assertIn("event: stream.cursor", first_chunk)
        self.assertNotIn("event: job.log", first_chunk)
        self.assertNotIn("private worker detail", first_chunk)

    def test_bootstrap_is_single_use_and_session_mutations_require_csrf(self):
        csrf = self.authenticate()
        reused = self.client.post("/api/v1/auth/bootstrap", json={"token": self.token})
        self.assertEqual(reused.status_code, 401)

        without_csrf = self.client.post("/api/v1/sessions", json={"name": "Rejected"})
        self.assertEqual(without_csrf.status_code, 403)
        created = self.client.post(
            "/api/v1/sessions",
            json={"name": "Web Session", "workflow_kind": "subtitles"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.get_json()["workflow_kind"], "subtitles")
        self.assertEqual(created.headers["ETag"], '"1"')

    def test_duplicate_session_name_requires_an_explicit_recoverable_overwrite(self):
        csrf = self.authenticate()
        headers = {"X-CSRF-Token": csrf}
        created = self.client.post(
            "/api/v1/sessions",
            json={"name": "Existing session"},
            headers=headers,
        )
        self.assertEqual(201, created.status_code, created.get_json())
        original = created.get_json()

        duplicate = self.client.post(
            "/api/v1/sessions",
            json={"name": "  EXISTING SESSION  "},
            headers=headers,
        )
        self.assertEqual(409, duplicate.status_code)
        self.assertEqual("duplicate_session", duplicate.get_json()["error"]["code"])
        self.assertEqual(
            original["id"],
            duplicate.get_json()["error"]["details"]["existing_session"]["id"],
        )

        replaced = self.client.post(
            "/api/v1/sessions",
            json={
                "name": "Existing session",
                "overwrite_session_id": original["id"],
                "overwrite_revision": original["revision"],
            },
            headers=headers,
        )
        self.assertEqual(201, replaced.status_code, replaced.get_json())
        self.assertNotEqual(original["id"], replaced.get_json()["id"])

        active = self.client.get("/api/v1/sessions").get_json()["items"]
        self.assertEqual([replaced.get_json()["id"]], [item["id"] for item in active])
        including_trash = self.client.get(
            "/api/v1/sessions?include_trashed=true"
        ).get_json()["items"]
        old = next(item for item in including_trash if item["id"] == original["id"])
        self.assertEqual("trashed", old["status"])

    def test_session_documents_uses_one_revision_query_for_all_documents(self):
        self.authenticate()
        workspace = self.app.extensions["pandrator"]["sessions"].create(
            "Document catalog"
        )
        database = self.app.extensions["pandrator"]["database"]
        base = utcnow()
        with database.session() as db_session:
            older = Document(
                session_id=workspace.id,
                stage="source",
                language="en",
                created_at=base,
            )
            newer = Document(
                session_id=workspace.id,
                stage="translation",
                language="pl",
                created_at=base + timedelta(seconds=1),
            )
            db_session.add_all([older, newer])
            db_session.flush()

            older_r1 = DocumentRevision(
                document_id=older.id,
                revision_number=1,
                content_hash="older-r1",
                reviewed=False,
                created_at=base + timedelta(seconds=2),
            )
            older_r2 = DocumentRevision(
                document_id=older.id,
                revision_number=2,
                parent_revision_id=older_r1.id,
                content_hash="older-r2",
                reviewed=True,
                created_at=base + timedelta(seconds=3),
            )
            newer_r1 = DocumentRevision(
                document_id=newer.id,
                revision_number=1,
                content_hash="newer-r1",
                reviewed=True,
                created_at=base + timedelta(seconds=4),
            )
            newer_r2 = DocumentRevision(
                document_id=newer.id,
                revision_number=2,
                parent_revision_id=newer_r1.id,
                content_hash="newer-r2",
                reviewed=False,
                created_at=base + timedelta(seconds=5),
            )
            db_session.add_all([older_r1, older_r2, newer_r1, newer_r2])
            db_session.flush()

            db_session.add_all(
                [
                    Segment(
                        revision_id=older_r1.id,
                        ordinal=0,
                        start_ms=0,
                        end_ms=1200,
                        text="Older first.",
                    ),
                    Segment(
                        revision_id=older_r1.id,
                        ordinal=1,
                        start_ms=1200,
                        end_ms=2400,
                        text="Older second.",
                    ),
                    Segment(
                        revision_id=older_r2.id,
                        ordinal=0,
                        start_ms=0,
                        end_ms=3600,
                        text="Older reviewed.",
                    ),
                    Segment(
                        revision_id=newer_r2.id,
                        ordinal=0,
                        start_ms=0,
                        end_ms=600,
                        text="Newer first.",
                    ),
                    Segment(
                        revision_id=newer_r2.id,
                        ordinal=1,
                        start_ms=600,
                        end_ms=1800,
                        text="Newer second.",
                    ),
                    Segment(
                        revision_id=newer_r2.id,
                        ordinal=2,
                        start_ms=1800,
                        end_ms=3300,
                        text="Newer third.",
                    ),
                ]
            )
            artifacts = []
            ownership = resolve_artifact_ownership(db_session, session_id=workspace.id)
            for index, revision in enumerate(
                [older_r1, older_r2, newer_r1, newer_r2], start=1
            ):
                artifacts.append(
                    Artifact(
                        workspace_id=ownership.workspace_id,
                        project_id=ownership.project_id,
                        session_id=workspace.id,
                        kind="subtitle",
                        role=f"revision-{revision.revision_number}",
                        relative_path=f"documents/revision-{index}.srt",
                        mime_type="text/plain",
                        size_bytes=index * 10,
                        state="current",
                        metadata_json={
                            "revision_id": revision.id,
                            "fixture_index": index,
                        },
                        created_at=base + timedelta(seconds=10 + index),
                    )
                )
            db_session.add_all(artifacts)
            db_session.flush()
            artifact_by_revision = {
                revision.id: artifact
                for revision, artifact in zip(
                    [older_r1, older_r2, newer_r1, newer_r2], artifacts, strict=False
                )
            }

        select_count = 0

        def count_selects(
            _connection, _cursor, statement, _parameters, _context, _executemany
        ):
            nonlocal select_count
            if statement.lstrip().upper().startswith("SELECT"):
                select_count += 1

        event.listen(database.engine, "before_cursor_execute", count_selects)
        try:
            response = self.client.get(f"/api/v1/sessions/{workspace.id}/documents")
        finally:
            event.remove(database.engine, "before_cursor_execute", count_selects)

        self.assertEqual(200, response.status_code)
        # Counts include fixed account, session, and workspace authorization lookups,
        # made before the handler and again in it, independent of document count.
        self.assertEqual(13, select_count)
        documents = response.get_json()["items"]
        self.assertEqual(
            [older.id, newer.id], [document["id"] for document in documents]
        )
        self.assertEqual(
            [[2, 1], [2, 1]],
            [
                [revision["revision_number"] for revision in document["revisions"]]
                for document in documents
            ],
        )

        expected = {
            older.id: {
                2: (older_r2, 1, 3600),
                1: (older_r1, 2, 2400),
            },
            newer.id: {
                2: (newer_r2, 3, 3300),
                1: (newer_r1, 0, 0),
            },
        }
        for document in documents:
            for revision_item in document["revisions"]:
                revision, segment_count, duration_ms = expected[document["id"]][
                    revision_item["revision_number"]
                ]
                self.assertEqual(revision.id, revision_item["id"])
                self.assertEqual(segment_count, revision_item["segment_count"])
                self.assertEqual(duration_ms, revision_item["duration_ms"])
                self.assertEqual(revision.reviewed, revision_item["reviewed"])
                self.assertEqual(revision.content_hash, revision_item["content_hash"])
                artifact = artifact_by_revision[revision.id]
                self.assertEqual(artifact.id, revision_item["artifact"]["id"])
                self.assertEqual(
                    revision.id,
                    revision_item["artifact"]["metadata_json"]["revision_id"],
                )

    def test_session_documents_skips_revision_query_when_session_has_no_documents(self):
        self.authenticate()
        workspace = self.app.extensions["pandrator"]["sessions"].create(
            "Empty document catalog"
        )
        database = self.app.extensions["pandrator"]["database"]
        select_count = 0

        def count_selects(
            _connection, _cursor, statement, _parameters, _context, _executemany
        ):
            nonlocal select_count
            if statement.lstrip().upper().startswith("SELECT"):
                select_count += 1

        event.listen(database.engine, "before_cursor_execute", count_selects)
        try:
            response = self.client.get(f"/api/v1/sessions/{workspace.id}/documents")
        finally:
            event.remove(database.engine, "before_cursor_execute", count_selects)

        self.assertEqual(200, response.status_code)
        self.assertEqual({"items": []}, response.get_json())
        # Counts include fixed account, session, and workspace authorization lookups,
        # made before the handler and again in it, independent of document count.
        self.assertEqual(12, select_count)

    def test_revision_conflicts_do_not_overwrite(self):
        csrf = self.authenticate()
        created = self.client.post(
            "/api/v1/sessions",
            json={"name": "Original"},
            headers={"X-CSRF-Token": csrf},
        )
        session_id = created.get_json()["id"]
        updated = self.client.patch(
            f"/api/v1/sessions/{session_id}",
            json={"name": "Updated"},
            headers={"X-CSRF-Token": csrf, "If-Match": '"1"'},
        )
        self.assertEqual(updated.status_code, 200)
        conflict = self.client.patch(
            f"/api/v1/sessions/{session_id}",
            json={"name": "Stale"},
            headers={"X-CSRF-Token": csrf, "If-Match": '"1"'},
        )
        self.assertEqual(conflict.status_code, 409)

    def test_static_shell_and_health_are_available_without_authentication(self):
        self.assertEqual(self.client.get("/api/v1/health").status_code, 200)
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"/_app/immutable/entry/", response.data)
        self.assertIn(b"/favicon-32.png", response.data)
        response.close()

        logo = self.client.get("/pandrator-logo.webp")
        self.assertEqual(logo.status_code, 200)
        self.assertEqual(logo.content_type, "image/webp")
        legacy_logo = self.client.get("/pandrator-logo.png")
        self.assertLess(len(logo.data), len(legacy_logo.data))
        logo.close()
        legacy_logo.close()

        favicon = self.client.get("/favicon-32.png")
        self.assertEqual(favicon.status_code, 200)
        self.assertEqual(favicon.content_type, "image/png")
        favicon.close()

    def test_frontend_script_assets_use_javascript_mime_without_authentication(self):
        static_app = (
            Path(__file__).resolve().parents[1] / "pandrator" / "web" / "static" / "_app"
        )
        js_assets = sorted(path for path in static_app.rglob("*.js") if path.is_file())
        mjs_assets = sorted(path for path in static_app.rglob("*.mjs") if path.is_file())
        self.assertTrue(js_assets)
        self.assertTrue(mjs_assets)
        asset_paths = tuple(
            f"/_app/{asset.relative_to(static_app).as_posix()}"
            for asset in (js_assets[0], mjs_assets[0])
        )
        with mock.patch("mimetypes.guess_type", return_value=("text/plain", None)):
            for asset_path in asset_paths:
                response = self.client.get(asset_path)
                try:
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.mimetype, "text/javascript")
                    self.assertEqual(
                        response.headers["Cache-Control"],
                        "public, max-age=31536000, immutable",
                    )
                finally:
                    response.close()

        missing_module = self.client.get("/_app/immutable/assets/missing.worker.mjs")
        try:
            self.assertEqual(missing_module.status_code, 404)
        finally:
            missing_module.close()

    def test_job_logs_endpoint_returns_the_durable_timeline(self):
        self.authenticate()
        job = self.app.extensions["pandrator"]["jobs"].enqueue(
            "noop", {"echo": "logged"}
        )

        response = self.client.get(f"/api/v1/jobs/{job.id}/logs")

        self.assertEqual(200, response.status_code)
        self.assertEqual("job.queued", response.get_json()["items"][0]["event_type"])

    def test_finalized_export_can_be_removed_without_deleting_source_artifacts(self):
        csrf = self.authenticate()
        headers = {"X-CSRF-Token": csrf}
        record = self.client.post(
            "/api/v1/sessions",
            json={"name": "Removable output", "workflow_kind": "voiceover"},
            headers=headers,
        ).get_json()
        extension = self.app.extensions["pandrator"]
        output_path = (
            extension["paths"].sessions
            / record["storage_key"]
            / "exports"
            / "finished.wav"
        )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(b"finished export")
        exported = extension["artifacts"].register(
            output_path,
            kind="export",
            role="export_mixed_audio",
            session_id=record["id"],
        )
        assembly_path = output_path.parent / "assembly.wav"
        assembly_path.write_bytes(b"reusable assembly")
        assembly = extension["artifacts"].register(
            assembly_path,
            kind="audio",
            role="assembled_audio",
            session_id=record["id"],
        )

        source_path = output_path.parent.parent / "original.wav"
        source_path.write_bytes(b"protected source")
        source = extension["artifacts"].register(
            source_path, kind="source", role="upload", session_id=record["id"]
        )
        rejected = self.client.delete(
            f"/api/v1/sessions/{record['id']}/outputs/{source.id}",
            headers=headers,
        )
        self.assertEqual(409, rejected.status_code)
        self.assertTrue(source_path.is_file())

        removed_assembly = self.client.delete(
            f"/api/v1/sessions/{record['id']}/outputs/{assembly.id}",
            headers=headers,
        )
        self.assertEqual(200, removed_assembly.status_code, removed_assembly.get_json())
        self.assertFalse(assembly_path.exists())
        self.assertTrue(output_path.is_file())
        self.assertTrue(source_path.is_file())

        removed = self.client.delete(
            f"/api/v1/sessions/{record['id']}/outputs/{exported.id}",
            headers=headers,
        )
        self.assertEqual(200, removed.status_code, removed.get_json())
        self.assertEqual("deleted", removed.get_json()["state"])
        self.assertFalse(output_path.exists())
        visible_ids = {
            item["id"]
            for item in self.client.get(
                f"/api/v1/artifacts?session_id={record['id']}"
            ).get_json()["items"]
        }
        self.assertNotIn(exported.id, visible_ids)
        deleted = self.client.get(
            f"/api/v1/artifacts?session_id={record['id']}&include_deleted=true"
        ).get_json()["items"]
        deleted_export = next(item for item in deleted if item["id"] == exported.id)
        self.assertEqual("deleted", deleted_export["state"])
        self.assertEqual(str(output_path.resolve()), deleted_export["path"])
        self.assertEqual(
            404, self.client.get(f"/api/v1/artifacts/{exported.id}/content").status_code
        )
        self.assertEqual([], extension["artifacts"].reconcile(record["id"]))

        output_path.write_bytes(b"replacement export")
        restored = extension["artifacts"].register(
            output_path,
            kind="export",
            role="export_mixed_audio",
            session_id=record["id"],
        )
        self.assertEqual(exported.id, restored.id)
        self.assertEqual("current", restored.state)
        self.assertNotIn("deleted_at", restored.metadata_json)

    def test_artifact_path_allocator_never_reuses_historical_registration(self):
        csrf = self.authenticate()
        record = self.client.post(
            "/api/v1/sessions",
            json={"name": "Immutable output path", "workflow_kind": "voiceover"},
            headers={"X-CSRF-Token": csrf},
        ).get_json()
        extension = self.app.extensions["pandrator"]
        output_path = (
            extension["paths"].sessions
            / record["storage_key"]
            / "exports"
            / "finished.mp4"
        )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(b"historical export")
        historical = extension["artifacts"].register(
            output_path,
            kind="export",
            role="export",
            session_id=record["id"],
        )
        output_path.unlink()

        allocated = extension["artifacts"].next_available_path(output_path)

        self.assertEqual(output_path.with_name("finished-2.mp4"), allocated)
        with extension["database"].session() as db_session:
            self.assertEqual("current", db_session.get(Artifact, historical.id).state)

    def test_output_only_artifact_list_filters_before_limit(self):
        csrf = self.authenticate()
        record = self.client.post(
            "/api/v1/sessions",
            json={"name": "Output-only listing", "workflow_kind": "voiceover"},
            headers={"X-CSRF-Token": csrf},
        ).get_json()
        extension = self.app.extensions["pandrator"]
        output_dir = extension["paths"].sessions / record["storage_key"] / "exports"
        output_dir.mkdir(parents=True, exist_ok=True)
        export_path = output_dir / "finished.mp4"
        export_path.write_bytes(b"finished")
        exported = extension["artifacts"].register(
            export_path,
            kind="export",
            role="export",
            session_id=record["id"],
        )
        for index in range(5):
            noise_path = output_dir / f"take-{index}.wav"
            noise_path.write_bytes(f"noise-{index}".encode())
            extension["artifacts"].register(
                noise_path,
                kind="audio",
                role="generation_take",
                session_id=record["id"],
            )

        response = self.client.get(
            f"/api/v1/artifacts?session_id={record['id']}&output_only=true&limit=1"
        )

        self.assertEqual(200, response.status_code)
        items = response.get_json()["items"]
        self.assertEqual([exported.id], [item["id"] for item in items])

    def test_workflow_is_source_aware_and_stage_run_queues_durable_job(self):
        csrf = self.authenticate()
        created = self.client.post(
            "/api/v1/sessions",
            json={"name": "Subtitle review", "workflow_kind": "voiceover"},
            headers={"X-CSRF-Token": csrf},
        ).get_json()
        session_id = created["id"]
        initial = self.client.get(f"/api/v1/sessions/{session_id}/workflow").get_json()
        self.assertEqual(initial["stages"][0]["status"], "unavailable")

        uploaded = self.client.post(
            "/api/v1/uploads",
            data={
                "session_id": session_id,
                "file": (
                    io.BytesIO(b"1\n00:00:00,000 --> 00:00:01,000\nHello\n"),
                    "source.srt",
                ),
            },
            headers={"X-CSRF-Token": csrf},
            content_type="multipart/form-data",
        )
        self.assertEqual(uploaded.status_code, 201)
        snapshot = self.client.get(f"/api/v1/sessions/{session_id}/workflow").get_json()
        by_key = {stage["key"]: stage for stage in snapshot["stages"]}
        self.assertNotIn("transcribe", by_key)
        self.assertEqual(by_key["correct"]["number"], 1)
        self.assertEqual(by_key["correct"]["status"], "ready")

        queued = self.client.post(
            f"/api/v1/sessions/{session_id}/stages/correct/run",
            json={"correction_model": "default"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(queued.status_code, 202)
        self.assertEqual(queued.get_json()["kind"], "dubbing.correct")

    def test_saved_translation_source_controls_lineage_and_stage_resolution(self):
        csrf = self.authenticate()
        created = self.client.post(
            "/api/v1/sessions",
            json={"name": "Exact translation source", "workflow_kind": "voiceover"},
            headers={"X-CSRF-Token": csrf},
        ).get_json()
        extension = self.app.extensions["pandrator"]
        session_id = created["id"]
        artifact_dir = extension["paths"].artifacts
        transcription_path = artifact_dir / "exact-source-transcription.srt"
        correction_path = artifact_dir / "exact-source-correction.srt"
        translation_path = artifact_dir / "exact-source-translation.srt"
        transcription_path.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nRaw source\n",
            encoding="utf-8",
        )
        correction_path.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nCorrected source\n",
            encoding="utf-8",
        )
        translation_path.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nOld translation\n",
            encoding="utf-8",
        )
        transcription = extension["artifacts"].register(
            transcription_path,
            kind="srt",
            role="transcription",
            session_id=session_id,
        )
        correction = extension["artifacts"].register(
            correction_path,
            kind="srt",
            role="correction",
            session_id=session_id,
            parent_ids=[transcription.id],
        )
        extension["artifacts"].register(
            translation_path,
            kind="srt",
            role="translation",
            session_id=session_id,
            parent_ids=[correction.id],
            metadata={"source_artifact_id": correction.id},
        )
        with extension["database"].session() as session:
            session.add(
                SessionSetting(
                    session_id=session_id,
                    section="translation",
                    value_json={"source_artifact_id": transcription.id},
                )
            )

        snapshot = extension["workflows"].snapshot(session_id)
        translation_stage = next(
            stage for stage in snapshot["stages"] if stage["key"] == "translate"
        )
        resolved = extension["workflows"].resolve_stage(
            session_id,
            "translate",
            settings={},
        )

        self.assertEqual("stale", translation_stage["status"])
        self.assertEqual(transcription.id, resolved.source_artifact_id)
        self.assertEqual(
            transcription.id,
            resolved.payload["source_artifact_id"],
        )

    def test_media_preview_waits_for_transcription_artifact(self):
        csrf = self.authenticate()
        record = self.client.post(
            "/api/v1/sessions",
            json={"name": "Media preview", "workflow_kind": "voiceover"},
            headers={"X-CSRF-Token": csrf},
        ).get_json()
        session_id = record["id"]
        uploaded = self.client.post(
            "/api/v1/uploads",
            data={
                "session_id": session_id,
                "file": (io.BytesIO(b"ID3fixture"), "source.mp3"),
            },
            headers={"X-CSRF-Token": csrf},
            content_type="multipart/form-data",
        )
        self.assertEqual(201, uploaded.status_code, uploaded.get_json())

        snapshot = self.client.get(f"/api/v1/sessions/{session_id}/workflow").get_json()
        self.assertEqual(
            "unavailable",
            next(stage for stage in snapshot["stages"] if stage["key"] == "preview")[
                "status"
            ],
        )

        extension = self.app.extensions["pandrator"]
        transcription_path = extension["paths"].artifacts / "media-preview.srt"
        transcription_path.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nReady\n", encoding="utf-8"
        )
        extension["artifacts"].register(
            transcription_path,
            kind="srt",
            role="transcription",
            session_id=session_id,
        )
        ready = self.client.get(f"/api/v1/sessions/{session_id}/workflow").get_json()
        self.assertEqual(
            "ready",
            next(stage for stage in ready["stages"] if stage["key"] == "preview")[
                "status"
            ],
        )

    def test_session_languages_are_first_class_and_revision_safe(self):
        csrf = self.authenticate()
        response = self.client.post(
            "/api/v1/sessions",
            json={
                "name": "Polish narration",
                "workflow_kind": "audiobook",
                "source_language": "pl",
            },
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(response.status_code, 201)
        record = response.get_json()
        self.assertEqual(record["source_language"], "pl")
        self.assertIsNone(record["target_language"])
        changed = self.client.patch(
            f"/api/v1/sessions/{record['id']}",
            json={"target_language": "en"},
            headers={"X-CSRF-Token": csrf, "If-Match": response.headers["ETag"]},
        )
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(changed.get_json()["target_language"], "en")


if __name__ == "__main__":
    unittest.main()
