import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from pandrator_manager import doctor as doctor_module
from pandrator_manager.api import create_api
from pandrator_manager.application import create_application
from pandrator_manager.doctor import ManagerDoctor
from pandrator_manager.models import (
    ComponentInspection,
    ComponentState,
    DesiredComponentState,
    HealthResult,
    HealthState,
    ManagedService,
    ProcessIdentity,
)
from pandrator_manager.supervisor import ProcessSupervisor


class _DiagnosticSupervisor:
    def __init__(self, services):
        self.services = list(services)

    def snapshot(self, *, wait_seconds=-1):
        return [service.model_copy(deep=True) for service in self.services]


class ManagerDoctorTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.application = create_application(self.temporary.name)
        self.layout = self.application.context.layout

    def check(self, report, check_id):
        return next(check for check in report.checks if check.id == check_id)

    def test_fresh_workspace_report_is_read_only_and_has_no_errors(self):
        revision = self.application.store.configuration_revision()
        events = self.application.store.event_bounds()
        report = self.application.doctor()

        self.assertTrue(report.healthy)
        self.assertEqual(report.summary["error"], 0)
        self.assertEqual(
            self.check(report, "database.manager").status,
            "pass",
        )
        self.assertEqual(
            self.application.store.configuration_revision(),
            revision,
        )
        self.assertEqual(self.application.store.event_bounds(), events)

    def test_what_can_only_be_removed_is_not_to_be_installed_again(self):
        definition = self.application.registry.definition("xtts_finetuning")
        self.assertEqual(("remove",), definition.supported_actions)
        present = ComponentInspection(component_id="xtts_finetuning", state=ComponentState.PRESENT)
        driver = self.application.registry.driver("xtts_finetuning")
        with patch.object(type(driver), "inspect", return_value=present):
            report = self.application.doctor()
        said = self.check(report, "component.xtts_finetuning")
        self.assertEqual("warning", said.status)
        self.assertFalse(said.repairable)
        self.assertIn("keep it if you still use it", said.message)

    def test_invalid_release_pointer_and_unsafe_ownership_are_errors(self):
        slot = self.layout.manager_versions / "1.0.0"
        slot.mkdir(parents=True)
        with self.application.store.transaction(write=True) as connection:
            connection.execute(
                """
                INSERT INTO release_slots(
                    product, version, slot_path, manifest_digest,
                    active, healthy, installed_at
                ) VALUES (?, ?, ?, ?, 1, 1, 0)
                """,
                ("pandrator-manager", "1.0.0", str(slot.resolve(strict=False)), "a" * 64),
            )
        pointer = self.layout.root / "manager" / "current.json"
        pointer.parent.mkdir(parents=True, exist_ok=True)
        pointer.write_text(
            json.dumps(
                {
                    "version": "1.0.0",
                    "path": str(Path(self.temporary.name).parent),
                }
            ),
            encoding="utf-8",
        )
        outside = Path(self.temporary.name).parent / "not-manager-owned"
        self.application.store.record_owned_path(
            outside,
            owner_kind="fixture",
            owner_id="fixture",
            evidence={},
        )

        report = self.application.doctor()

        self.assertFalse(report.healthy)
        self.assertEqual(
            self.check(report, "release.pandrator-manager.pointer").status,
            "error",
        )
        ownership = self.check(report, "ownership.manifest")
        self.assertEqual(ownership.status, "error")
        self.assertEqual(
            ownership.details["unsafe_paths"],
            [str(outside.resolve(strict=False))],
        )

    def test_source_component_pointer_is_not_treated_as_a_release_bundle(self):
        slot = self.layout.app_versions / "source-revision"
        slot.mkdir(parents=True)
        pointer = self.layout.root / "app" / "current.json"
        pointer.parent.mkdir(parents=True, exist_ok=True)
        pointer.write_text(
            json.dumps(
                {
                    "component_id": "pandrator",
                    "version": slot.name,
                    "path": str(slot),
                    "activated_by": "source-install",
                }
            ),
            encoding="utf-8",
        )

        check = self.check(
            self.application.doctor(),
            "release.pandrator.pointer",
        )

        self.assertEqual(check.status, "pass")
        self.assertFalse(check.repairable)
        self.assertIsNone(check.repair_target)
        self.assertEqual(check.details["install_mode"], "source_component")
        self.assertEqual(check.details["slot_path"], str(slot.resolve()))

    def test_desired_unhealthy_service_is_repairable(self):
        service = ManagedService(
            id="tts.fixture",
            component_id="xtts",
            service_key="tts.fixture",
            desired_running=True,
            health=HealthResult(
                state=HealthState.UNHEALTHY,
                service_id="tts.fixture",
                message="fixture failure",
            ),
        )
        report = self.application.doctor(supervisor=_DiagnosticSupervisor([service]))
        check = self.check(report, "service.tts.fixture")
        self.assertEqual(check.status, "error")
        self.assertTrue(check.repairable)
        self.assertEqual(check.repair_target, "service:tts.fixture")
        self.assertIn("Its last message: fixture failure.", check.message)

    def test_slow_service_is_a_warning_and_not_repairable(self):
        service = ManagedService(
            id="tts.fixture",
            component_id="xtts",
            service_key="tts.fixture",
            desired_running=True,
            health=HealthResult(state=HealthState.DEGRADED, service_id="tts.fixture"),
        )
        report = self.application.doctor(supervisor=_DiagnosticSupervisor([service]))
        check = self.check(report, "service.tts.fixture")
        self.assertEqual(check.status, "warning")
        self.assertFalse(check.repairable)
        self.assertIsNone(check.repair_target)

    def test_a_service_that_starts_is_not_an_error(self):
        service = ManagedService(
            id="tts.fixture",
            component_id="xtts",
            service_key="tts.fixture",
            desired_running=True,
            health=HealthResult(state=HealthState.STARTING, service_id="tts.fixture"),
        )
        report = self.application.doctor(supervisor=_DiagnosticSupervisor([service]))
        check = self.check(report, "service.tts.fixture")
        self.assertEqual("pass", check.status)
        self.assertIn("is starting", check.message)
        self.assertFalse(check.repairable)

    def test_whatever_says_repairable_has_something_that_repairs_it(self):
        # A part that is wanted and not there, a lost launcher record, a
        # missing login entry, missing files and an unknown working folder.
        definition = self.application.registry.definitions()[1]
        self.application.store.save_component(
            self.application.inspect_component(definition.id),
            desired=DesiredComponentState(present=True),
        )
        self.application.store.record_owned_path(
            self.layout.services / "gone",
            owner_kind="component",
            owner_id="xtts",
            evidence={},
        )
        left = self.layout.staging / "no-such-operation"
        left.mkdir(parents=True)
        long_ago = time.time() - 3 * 24 * 60 * 60
        os.utime(left, (long_ago, long_ago))
        running = ManagedService(
            id="tts.running",
            component_id="xtts",
            service_key="tts.running",
            desired_running=True,
            health=HealthResult(state=HealthState.UNHEALTHY, service_id="tts.running"),
            process=ProcessIdentity(
                pid=1, create_time=1.0, executable="x", manager_instance_id="x"
            ),
        )
        report = self.application.doctor(supervisor=_DiagnosticSupervisor([running]))

        findings = [check for check in report.checks if check.status != "pass"]
        self.assertTrue(findings)
        for check in findings:
            if check.repairable:
                # The pages have a button for these two, and nothing else.
                self.assertRegex(check.repair_target or "", "^(component|service):", check.id)
            else:
                self.assertIsNone(check.repair_target, check.id)
                self.assertGreater(check.message.count("."), 1, check.message)
        residue = self.check(report, "transaction.residue")
        self.assertFalse(residue.repairable)
        self.assertFalse(self.check(report, "service.tts.running").repairable)
        self.assertTrue(self.check(report, f"component.{definition.id}").repairable)

    def test_positively_identified_legacy_ownership_is_warning_not_unsafe(self):
        legacy = self.layout.root / "xtts2_api"
        legacy.mkdir()
        self.application.store.record_owned_path(
            legacy,
            owner_kind="legacy_component",
            owner_id="xtts",
            evidence={"markers": ["xtts2_api/run.py"]},
        )

        report = self.application.doctor()
        ownership = self.check(report, "ownership.manifest")

        self.assertEqual(ownership.status, "warning")
        self.assertEqual(ownership.details["unsafe_paths"], [])
        self.assertEqual(ownership.details["legacy_paths"], [str(legacy)])

    def test_authenticated_api_exposes_typed_report(self):
        self.application.instance_id = "doctor-test"
        supervisor = ProcessSupervisor(
            self.application.context,
            self.application.store,
            manager_instance_id="doctor-test",
        )
        api = create_api(
            self.application,
            supervisor,
            client_secret="s" * 43,
        )
        response = api.test_client().get(
            "/v1/doctor",
            headers={"Authorization": f"Bearer {'s' * 43}"},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertIn("healthy", payload)
        self.assertGreater(len(payload["checks"]), 1)

    def write_application_database(self):
        database = self.layout.data / "pandrator.sqlite3"
        database.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT)")
            connection.executemany(
                "INSERT INTO t(v) VALUES (?)", (("x" * 300,) for _ in range(2000))
            )

    def test_a_stopping_manager_abandons_the_full_library_check(self):
        # The full check reads the whole database: minutes on a large library,
        # and the daemon's shutdown stops it through SQLite's progress handler.
        self.write_application_database()
        database = self.layout.data / "pandrator.sqlite3"
        stop = threading.Event()
        with patch.object(doctor_module, "_PROGRESS_STEP_COUNT", 100):
            result = doctor_module._full_library_check(database, stop=stop)
            self.assertEqual(result["status"], "ok")
            stop.set()
            stopped = doctor_module._full_library_check(database, stop=stop)
        self.assertEqual(stopped["status"], "stopped")

    def test_a_stopping_manager_abandons_the_state_database_check(self):
        # The state database is read in full too, and the scan stops with the
        # Manager: no later check group runs once it is shutting down.
        self.assertEqual("pass", self.check(self.application.doctor(), "database.manager").status)
        stop = threading.Event()
        stop.set()
        with patch.object(doctor_module, "_STOP_CHECK_STEPS", 100):
            report = self.application.doctor(stop=stop)
        stopped = self.check(report, "database.manager")
        self.assertEqual("warning", stopped.status)
        self.assertIn("stopped", stopped.message)
        self.assertEqual(
            [],
            [
                check.id
                for check in report.checks
                if check.id.startswith(("release.", "service.", "ownership."))
            ],
        )
        self.assertTrue(report.healthy)

    def test_a_request_during_an_inspection_shares_it(self):
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        inspected = []
        inspect = ManagerDoctor.inspect

        def held(doctor):
            inspected.append(doctor)
            started.set()
            release.wait(120)
            return inspect(doctor)

        reports = []
        with patch.object(ManagerDoctor, "inspect", held):
            first = threading.Thread(target=lambda: reports.append(self.application.doctor()))
            first.start()
            self.assertTrue(started.wait(10))
            second = threading.Thread(target=lambda: reports.append(self.application.doctor()))
            second.start()
            second.join(0.3)
            self.assertTrue(second.is_alive())
            release.set()
            first.join(30)
            second.join(30)
            self.assertEqual(len(inspected), 1)
            self.assertIs(reports[0], reports[1])
            self.application.doctor()
        self.assertEqual(len(inspected), 2)

    def test_the_api_stops_the_check_when_the_manager_shuts_down(self):
        self.write_application_database()
        self.application.instance_id = "doctor-test"
        supervisor = ProcessSupervisor(
            self.application.context,
            self.application.store,
            manager_instance_id="doctor-test",
        )
        shutting_down = threading.Event()
        shutting_down.set()
        api = create_api(
            self.application,
            supervisor,
            client_secret="s" * 43,
            shutdown_event=shutting_down,
        )
        with patch.object(doctor_module, "_STOP_CHECK_STEPS", 100):
            response = api.test_client().get(
                "/v1/doctor",
                headers={"Authorization": f"Bearer {'s' * 43}"},
            )
        self.assertEqual(response.status_code, 200)
        checks = {item["id"]: item for item in response.get_json()["checks"]}
        self.assertEqual(checks["database.pandrator"]["status"], "warning")

    def test_ordinary_doctor_reports_alembic_revision_without_comparing(self):
        database = self.layout.data / "pandrator.sqlite3"
        database.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("CREATE TABLE alembic_version(version_num TEXT NOT NULL)")
            connection.execute("INSERT INTO alembic_version VALUES ('abc123def456')")
        report = self.application.doctor()
        check = self.check(report, "database.pandrator")
        self.assertEqual(check.status, "pass")
        self.assertEqual(check.details["alembic_revision"], "abc123def456")

    def test_last_library_check_survives_a_restart_and_a_stopped_check_does_not_replace_it(
        self,
    ):
        with patch.object(
            doctor_module,
            "_full_library_check",
            return_value={"status": "ok", "quick_check": ["ok"]},
        ):
            self.application.start_library_check()
            self.assertTrue(self.application._library_check_run.done.wait(10))
        fresh = create_application(self.temporary.name)
        check = self.check(fresh.doctor(), "database.pandrator.full_check")
        self.assertEqual(check.status, "pass")
        self.assertEqual(check.details["status_of_check"], "ok")
        self.assertIn("ran at", check.message)

        with patch.object(
            doctor_module,
            "_full_library_check",
            return_value={"status": "stopped"},
        ):
            fresh.start_library_check()
            self.assertTrue(fresh._library_check_run.done.wait(10))
        restarted = create_application(self.temporary.name)
        self.assertEqual(
            self.check(restarted.doctor(), "database.pandrator.full_check").details[
                "status_of_check"
            ],
            "ok",
        )

    def test_a_damaged_library_is_called_damaged(self):
        self.write_application_database()
        database = self.layout.data / "pandrator.sqlite3"
        whole = database.read_bytes()
        broken_page = bytearray(whole)
        broken_page[8 * 4096 : 9 * 4096] = b"\xff" * 4096
        cases = {
            "a page of rubbish": bytes(broken_page),
            "cut short": whole[: len(whole) // 2],
            "not a database": b"nothing of the kind" * 500,
        }
        for name, content in cases.items():
            with self.subTest(name):
                database.write_bytes(content)
                result = doctor_module._full_library_check(database)
                self.assertEqual("damaged", result["status"])
                self.assertNotEqual(["ok"], result["quick_check"])
                self.application._last_library_check = {
                    "result": result,
                    "finished_at": "2026-12-28T20:00:00+00:00",
                }
                check = self.check(self.application.doctor(), "database.pandrator.full_check")
                self.assertEqual("error", check.status)
                self.assertIn("damaged", check.message)
                state, _details = doctor_module._sqlite_health(database)
                self.assertEqual("error", state)

    def test_library_check_routes_are_in_the_manager_openapi(self):
        from pandrator_manager.api.openapi import build_openapi

        document = build_openapi(session_cookie="pandrator-manager-session")
        paths = document["paths"]["/v1/doctor/library"]
        self.assertEqual(sorted(paths), ["get", "post"])
        for method in ("get", "post"):
            self.assertIn(
                {"managerAutomationBearer": ["manager.read"]},
                paths[method]["security"],
            )

    @unittest.skipIf(os.name == "nt", "sparse file sizing")
    def test_ordinary_doctor_finishes_within_two_seconds_on_an_eight_gigabyte_library(
        self,
    ):
        database = self.layout.data / "pandrator.sqlite3"
        database.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT)")
            connection.execute("PRAGMA user_version = 0")
        with database.open("r+b") as handle:
            handle.truncate(8 * 1024 * 1024 * 1024)
        test = self
        real_sqlite = doctor_module.sqlite3

        class GuardedConnection:
            def __init__(self, connection, target):
                self._connection = connection
                self._target = str(target)

            def execute(self, statement, *args, **kwargs):
                if (
                    "quick_check" in str(statement).casefold()
                    and str(database.resolve()) in self._target
                ):
                    test.fail("quick_check ran on the large library")
                return self._connection.execute(statement, *args, **kwargs)

            def set_progress_handler(self, *args, **kwargs):
                return self._connection.set_progress_handler(*args, **kwargs)

            def close(self):
                return self._connection.close()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return self._connection.__exit__(*exc)

        class GuardedSQLite:
            Error = real_sqlite.Error

            @staticmethod
            def connect(*args, **kwargs):
                target = args[0] if args else kwargs.get("database")
                return GuardedConnection(real_sqlite.connect(*args, **kwargs), target)

        started = time.monotonic()
        with patch.object(doctor_module, "sqlite3", GuardedSQLite):
            report = self.application.doctor()
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual(report.summary["error"], 0)
        self.assertEqual(
            self.check(report, "database.pandrator.full_check").status,
            "pass",
        )

    def test_two_callers_share_one_full_library_check_with_progress_and_date(self):
        self.write_application_database()
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        calls = []

        def held(path, *, progress=None, stop=None):
            calls.append(path)
            started.set()
            release.wait(120)
            return {
                "status": "ok",
                "path": str(path),
                "quick_check": ["ok"],
                "user_version": 0,
                "pages_total": 100,
                "steps": 2000,
            }

        started_results = []
        joined = threading.Event()
        real_lock = self.application._library_check_lock
        entries = [0]

        class ObservingLock:
            def __enter__(self):
                entries[0] += 1
                if entries[0] == 2:
                    joined.set()
                return real_lock.__enter__()

            def __exit__(self, *exc):
                return real_lock.__exit__(*exc)

        with (
            patch.object(doctor_module, "_full_library_check", held),
            patch.object(self.application, "_library_check_lock", ObservingLock()),
        ):
            first = threading.Thread(
                target=lambda: started_results.append(self.application.start_library_check())
            )
            second = threading.Thread(
                target=lambda: started_results.append(self.application.start_library_check())
            )
            first.start()
            try:
                self.assertTrue(started.wait(10))
                second.start()
                self.assertTrue(joined.wait(10))
            finally:
                release.set()
            first.join(30)
            second.join(30)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(started_results), 2)
        self.assertTrue(started_results[0]["running"])
        self.assertEqual(started_results[0]["started_at"], started_results[1]["started_at"])
        self.assertTrue(self.application._library_check_run.done.wait(10))
        status = self.application.library_check_status()
        self.assertFalse(status["running"])
        self.assertEqual(status["result"]["quick_check"], ["ok"])
        full = self.check(self.application.doctor(), "database.pandrator.full_check")
        self.assertEqual(full.status, "pass")
        self.assertEqual(full.details["checked_at"], status["finished_at"])


if __name__ == "__main__":
    unittest.main()
