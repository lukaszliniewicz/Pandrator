import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import ExitStack, closing
from pathlib import Path

from pandrator.web.db.database import Database, upgrade_database
from pandrator.web.jobs import model_maintenance as application_side
from pandrator.web.jobs.jobs import JobQueue
from pandrator.web.jobs.model_maintenance import (
    MANAGER_TERMINAL_OPERATION_STATES,
    engines_being_changed,
    ensure_app_job_allowed,
    managed_manager_database,
)
from pandrator_manager import model_maintenance as manager_side
from pandrator_manager.context import WorkspaceLayout
from pandrator_manager.errors import ManagerError
from pandrator_manager.model_maintenance import (
    ensure_application_quiescent_for_model_maintenance,
    plan_touches_audio_cpp,
)
from pandrator_manager.models import PREPARING_KINDS, TERMINAL_OPERATION_STATES


def _create_manager_database(root: Path, *, state: str, component_id: str) -> Path:
    database = root / "state" / "manager.sqlite3"
    database.parent.mkdir(parents=True, exist_ok=True)
    plan = {
        "tasks": [
            {
                "id": "stage",
                "kind": "stage_component",
                "label": "Stage",
                "component_id": component_id,
            }
        ]
    }
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.executescript(
            """
            CREATE TABLE plans (
                plan_id TEXT PRIMARY KEY,
                plan_json TEXT NOT NULL
            );
            CREATE TABLE operations (
                operation_id TEXT PRIMARY KEY,
                plan_id TEXT NOT NULL,
                state TEXT NOT NULL,
                updated_at REAL NOT NULL
            );
            """
        )
        connection.execute(
            "INSERT INTO plans(plan_id, plan_json) VALUES (?, ?)",
            ("plan-1", json.dumps(plan)),
        )
        connection.execute(
            """
            INSERT INTO operations(operation_id, plan_id, state, updated_at)
            VALUES (?, ?, ?, ?)
            """,
            ("operation-1", "plan-1", state, 1.0),
        )
    return database


def _create_application_database(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    upgrade_database(path)


def _create_minimal_application_database(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.executescript(
            """
            CREATE TABLE jobs (
                id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE generation_runs (
                id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            """
        )


class ModelMaintenanceGuardTests(unittest.TestCase):
    def test_web_terminal_state_mirror_matches_manager_model(self):
        self.assertEqual(
            MANAGER_TERMINAL_OPERATION_STATES,
            {state.value for state in TERMINAL_OPERATION_STATES},
        )

    def test_both_programs_have_the_same_lists(self):
        for name in ("SERVICE_KEYS", "JOBS_WITHOUT_ENGINE"):
            self.assertEqual(getattr(application_side, name), getattr(manager_side, name), name)
        self.assertEqual(application_side.PREPARING_KINDS, PREPARING_KINDS)

    def test_standalone_app_skips_manager_lookup(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "pandrator.sqlite3"
            self.assertIsNone(managed_manager_database(database))
            ensure_app_job_allowed(database)

    def test_web_rejects_audio_cpp_operation_and_caller_rollback_removes_job(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as cleanup:
            base = Path(directory) / "Pandrator"
            database_path = base / "data" / "pandrator.sqlite3"
            _create_application_database(database_path)
            _create_manager_database(
                base,
                state="queued",
                component_id="audio_cpp",
            )
            database = Database(database_path)
            cleanup.callback(database.dispose)
            queue = JobQueue(database)

            with self.assertRaisesRegex(ValueError, "changing audio.cpp at the moment"):
                with database.session() as session:
                    queue.enqueue_in_session(session, "noop", {})

            with closing(sqlite3.connect(database_path)) as connection, connection:
                count = connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
            self.assertEqual(0, count)

    def test_the_phase_and_the_engine_decide_which_work_has_to_wait(self):
        owner = {"component_id": "audio_cpp"}

        def refused(stop: dict | None, state: str, attempt: int, kind: str, *keys: str) -> bool:
            tasks = [{"id": "stage", "kind": "stage_audio_cpp", **owner}]
            if stop is not None:
                tasks.append({"id": "stop", "kind": "stop_service", "inputs": stop, **owner})
            tasks.append({"id": "activate", "kind": "activate_component", **owner})
            changes = ("stop", "activate") if stop is not None else ("activate",)
            with closing(sqlite3.connect(manager_database)) as connection, connection:
                connection.execute("UPDATE plans SET plan_json=?", (json.dumps({"tasks": tasks}),))
                connection.execute("DELETE FROM operation_tasks")
                connection.executemany(
                    "INSERT INTO operation_tasks VALUES ('operation-1', ?, ?, ?)",
                    [
                        ("stage", "succeeded", 1),
                        (changes[0], state, attempt),
                        *((task, "pending", 0) for task in changes[1:]),
                    ],
                )
            try:
                ensure_app_job_allowed(application_database, kind, keys)
            except ValueError as error:
                named = {"audio_cpp": "audio.cpp", "rvc": "RVC"}[owner["component_id"]]
                self.assertIn(f"changing {named} at the moment", str(error))
                return True
            return False

        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "Pandrator"
            application_database = base / "data" / "pandrator.sqlite3"
            _create_minimal_application_database(application_database)
            manager_database = _create_manager_database(
                base, state="running", component_id="audio_cpp"
            )
            with closing(sqlite3.connect(manager_database)) as connection, connection:
                connection.execute(
                    "CREATE TABLE operation_tasks "
                    "(operation_id TEXT, task_id TEXT, state TEXT, attempt INTEGER)"
                )
            speaks = ("generation.run", "session:1", "service:tts:audio_cpp")
            elsewhere = ("generation.run", "session:1", "service:tts:openai")
            waits = {"waits_for_work": True}
            # A first installation has nothing to stop.
            for stop in (waits, None):
                # It downloads.
                self.assertFalse(refused(stop, "pending", 0, *speaks))
                # It is at work on its first change, or was interrupted in it.
                self.assertTrue(refused(stop, "running", 1, *speaks))
                self.assertTrue(refused(stop, "pending", 1, *speaks))
                # It is as it was, while something else is still being undone. A
                # narration that was paused for the change goes on now or never.
                self.assertFalse(refused(stop, "rolled_back", 1, *speaks))
                self.assertFalse(refused(stop, "running", 1, *elsewhere))
                self.assertFalse(refused(stop, "running", 1, "sound.mix", "session:1"))
                # An export can run a program of audio.cpp, and does not say so.
                self.assertTrue(refused(stop, "running", 1, "export.create", "session:1"))
            # An older Manager stops the engine first, and gives up beside any work.
            self.assertTrue(refused({}, "pending", 0, *speaks))
            self.assertTrue(refused({}, "pending", 0, *elsewhere))

            # A narration may change the voice afterwards without saying so.
            owner["component_id"] = "rvc"
            self.assertTrue(refused(waits, "running", 1, *speaks))
            self.assertTrue(refused(waits, "running", 1, *elsewhere))
            self.assertFalse(refused(waits, "running", 1, "subtitles.translate", "service:llm"))

    def test_terminal_or_unrelated_manager_operation_does_not_block_app(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "Pandrator"
            database_path = base / "data" / "pandrator.sqlite3"
            _create_application_database(database_path)
            _create_manager_database(base, state="succeeded", component_id="xtts")
            self.assertEqual({}, engines_being_changed(base / "state" / "manager.sqlite3"))
            ensure_app_job_allowed(database_path)

    def test_malformed_known_manager_database_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "Pandrator"
            database_path = base / "data" / "pandrator.sqlite3"
            _create_application_database(database_path)
            manager_database = base / "state" / "manager.sqlite3"
            manager_database.parent.mkdir(parents=True, exist_ok=True)
            manager_database.write_text("not sqlite", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "managed Manager database"):
                ensure_app_job_allowed(database_path)

    def test_active_manager_operation_without_plan_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "Pandrator"
            database_path = base / "data" / "pandrator.sqlite3"
            _create_application_database(database_path)
            manager_database = _create_manager_database(
                base,
                state="succeeded",
                component_id="xtts",
            )
            with closing(sqlite3.connect(manager_database)) as connection, connection:
                connection.execute(
                    "INSERT INTO operations(operation_id, plan_id, state, updated_at) "
                    "VALUES (?, ?, ?, ?)",
                    ("operation-missing-plan", "missing-plan", "queued", 2.0),
                )

            with self.assertRaisesRegex(ValueError, "operation plan"):
                ensure_app_job_allowed(database_path)

    def test_terminal_historical_plan_is_not_parsed_by_active_guard(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "Pandrator"
            database_path = base / "data" / "pandrator.sqlite3"
            _create_application_database(database_path)
            manager_database = _create_manager_database(
                base,
                state="succeeded",
                component_id="xtts",
            )
            with closing(sqlite3.connect(manager_database)) as connection, connection:
                connection.execute(
                    "INSERT INTO plans(plan_id, plan_json) VALUES (?, ?)",
                    ("malformed-history", "not json"),
                )
                connection.execute(
                    "INSERT INTO operations(operation_id, plan_id, state, updated_at) "
                    "VALUES (?, ?, ?, ?)",
                    ("operation-history", "malformed-history", "failed", 2.0),
                )

            ensure_app_job_allowed(database_path)

    def test_valid_descriptor_for_another_root_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "Pandrator"
            other = Path(directory) / "other"
            database_path = base / "data" / "pandrator.sqlite3"
            _create_application_database(database_path)
            _create_manager_database(base, state="succeeded", component_id="xtts")
            descriptor = other / "Pandrator" / "state" / "connection.json"
            descriptor.parent.mkdir(parents=True)
            descriptor.write_text(
                json.dumps({"workspace": str(other)}),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "does not match"):
                managed_manager_database(database_path, descriptor_path=descriptor)

    def test_manager_allows_initial_install_without_app_database(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = WorkspaceLayout.from_value(directory)
            layout.state.mkdir(parents=True)
            ensure_application_quiescent_for_model_maintenance(layout)

    def test_manager_rejects_active_job_with_short_writer_transaction(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = WorkspaceLayout.from_value(directory)
            application_database = layout.data / "pandrator.sqlite3"
            _create_minimal_application_database(application_database)
            with closing(sqlite3.connect(application_database)) as connection, connection:
                connection.execute(
                    "INSERT INTO jobs(id, kind, status, created_at) VALUES (?, ?, ?, ?)",
                    ("job-1", "noop", "queued", 1.0),
                )

            with self.assertRaises(ManagerError) as raised:
                ensure_application_quiescent_for_model_maintenance(layout)
            self.assertEqual("application_busy", raised.exception.code)

            with closing(sqlite3.connect(application_database)) as first, first:
                with closing(sqlite3.connect(application_database)) as second, second:
                    first.execute("BEGIN IMMEDIATE")
                    first.execute("UPDATE jobs SET status='running' WHERE id='job-1'")
                    first.commit()
                    second.execute("BEGIN")
                    self.assertEqual(
                        "running",
                        second.execute("SELECT status FROM jobs WHERE id='job-1'").fetchone()[0],
                    )

    def test_manager_first_and_app_first_orderings_have_deterministic_outcomes(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "Pandrator"
            app_database = base / "data" / "pandrator.sqlite3"
            _create_minimal_application_database(app_database)

            # Manager-first: the durable manager operation makes app enqueue
            # fail before its caller commits the queued job.
            manager_database = _create_manager_database(
                base,
                state="running",
                component_id="audio_cpp",
            )
            self.assertEqual({"audio_cpp": False}, engines_being_changed(manager_database))
            with self.assertRaises(ValueError):
                ensure_app_job_allowed(app_database)

            # App-first: an independent writer transaction is visible to the
            # manager's BEGIN IMMEDIATE check once the app transaction commits.
            ready = threading.Event()
            checked = threading.Event()
            failure: list[Exception] = []
            first = sqlite3.connect(app_database, isolation_level=None)
            first.execute("BEGIN IMMEDIATE")
            first.execute(
                "INSERT INTO jobs(id, kind, status, created_at) VALUES (?, ?, ?, ?)",
                ("job-1", "noop", "queued", 1.0),
            )
            ready.set()

            def manager_check() -> None:
                ready.wait()
                try:
                    ensure_application_quiescent_for_model_maintenance(
                        WorkspaceLayout.from_value(directory)
                    )
                except Exception as error:  # noqa: BLE001 - assert exact outcome below
                    failure.append(error)
                finally:
                    checked.set()

            thread = threading.Thread(target=manager_check)
            thread.start()
            first.commit()
            self.assertTrue(checked.wait(timeout=30))
            thread.join(timeout=30)
            first.close()
            self.assertEqual(1, len(failure))
            self.assertIsInstance(failure[0], ManagerError)

    def test_typed_manager_plan_uses_audio_cpp_component_id(self):
        class Task:
            def __init__(self, component_id):
                self.component_id = component_id

        class Plan:
            def __init__(self, *component_ids):
                self.tasks = tuple(Task(component_id) for component_id in component_ids)

        self.assertTrue(plan_touches_audio_cpp(Plan("audio_cpp")))
        self.assertFalse(plan_touches_audio_cpp(Plan("audiocpp")))
        self.assertFalse(plan_touches_audio_cpp(Plan()))


if __name__ == "__main__":
    unittest.main()
