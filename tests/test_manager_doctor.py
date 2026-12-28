import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from pandrator_manager import doctor as doctor_module
from pandrator_manager.api import create_api
from pandrator_manager.application import create_application
from pandrator_manager.doctor import ManagerDoctor
from pandrator_manager.models import (
    HealthResult,
    HealthState,
    ManagedService,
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

    def test_invalid_release_pointer_and_unsafe_ownership_are_errors(self):
        slot = self.layout.app_versions / "1.0.0"
        slot.mkdir(parents=True)
        with self.application.store.transaction(write=True) as connection:
            connection.execute(
                """
                INSERT INTO release_slots(
                    product, version, slot_path, manifest_digest,
                    active, healthy, installed_at
                ) VALUES (?, ?, ?, ?, 1, 1, 0)
                """,
                ("pandrator", "1.0.0", str(slot.resolve(strict=False)), "a" * 64),
            )
        pointer = self.layout.root / "app" / "current.json"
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
            self.check(report, "release.pandrator.pointer").status,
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
        report = self.application.doctor(
            supervisor=_DiagnosticSupervisor([service])
        )
        check = self.check(report, "service.tts.fixture")
        self.assertEqual(check.status, "error")
        self.assertTrue(check.repairable)
        self.assertEqual(check.repair_target, "component:xtts")

    def test_slow_service_is_a_warning_and_not_repairable(self):
        service = ManagedService(
            id="tts.fixture",
            component_id="xtts",
            service_key="tts.fixture",
            desired_running=True,
            health=HealthResult(state=HealthState.DEGRADED, service_id="tts.fixture"),
        )
        report = self.application.doctor(
            supervisor=_DiagnosticSupervisor([service])
        )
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

    def test_a_stopping_manager_abandons_the_application_database_check(self):
        # The check reads the whole database: minutes on a large library, and
        # the daemon's shutdown waits for every request still running.
        self.write_application_database()
        stop = threading.Event()
        with patch.object(doctor_module, "_STOP_CHECK_STEPS", 100):
            running = self.check(self.application.doctor(stop=stop), "database.pandrator")
            stop.set()
            stopped = self.check(self.application.doctor(stop=stop), "database.pandrator")
        self.assertEqual(running.status, "pass")
        self.assertEqual(stopped.status, "warning")
        self.assertIn("stopped", stopped.message)

    def test_a_stopping_manager_abandons_the_state_database_check(self):
        # The state database is read in full too, and the scan stops with the
        # Manager: no later check group runs once it is shutting down.
        self.assertEqual(
            "pass", self.check(self.application.doctor(), "database.manager").status
        )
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
        inspected = []
        inspect = ManagerDoctor.inspect

        def held(doctor):
            inspected.append(doctor)
            started.set()
            release.wait(10)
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
            first.join(10)
            second.join(10)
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


if __name__ == "__main__":
    unittest.main()
