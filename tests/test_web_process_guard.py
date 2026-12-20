import hashlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import psutil

from pandrator.runtime import DataPaths
from pandrator.web.cli import _database, command_worker
from pandrator.web.process_guard import (
    WorkerLiveness,
    WorkerPresence,
    worker_is_alive,
    worker_liveness_dir,
)


def liveness_record_path(directory: Path, worker_id: str, pid: int | None = None) -> Path:
    """The record name the worker module derives from a worker id and process."""
    digest = hashlib.sha256(worker_id.encode("utf-8")).hexdigest()[:32]
    return directory / f"{digest}-{os.getpid() if pid is None else pid}.json"


def write_liveness_record(directory: Path, worker_id: str, **fields) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        "worker_id": worker_id,
        "host": socket.gethostname(),
        "pid": os.getpid(),
        **fields,
    }
    path = liveness_record_path(directory, worker_id, int(payload["pid"]))
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


class WorkerPresenceTests(unittest.TestCase):
    def test_second_live_worker_is_reported_without_replacing_owner(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "worker.json"
            with WorkerPresence(marker, "first") as first:
                self.assertTrue(first.acquired)
                with WorkerPresence(marker, "second") as second:
                    self.assertFalse(second.acquired)
                    self.assertEqual(os.getpid(), second.conflict["pid"])
                    self.assertEqual("first", second.conflict["worker_id"])
                self.assertTrue(marker.is_file())
                self.assertEqual("first", json.loads(marker.read_text(encoding="utf-8"))["worker_id"])
            self.assertFalse(marker.exists())

    def test_stale_worker_record_is_replaced_and_released(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "worker.json"
            marker.write_text(
                json.dumps({"pid": 999999999, "worker_id": "stale", "token": "stale"}),
                encoding="utf-8",
            )
            with WorkerPresence(marker, "replacement") as presence:
                self.assertTrue(presence.acquired)
                self.assertIsNone(presence.conflict)
                payload = json.loads(marker.read_text(encoding="utf-8"))
                self.assertEqual("replacement", payload["worker_id"])
                self.assertEqual(os.getpid(), payload["pid"])
            self.assertFalse(marker.exists())

    def test_data_paths_places_presence_record_at_data_root(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = DataPaths.from_value(directory)
            self.assertEqual(paths.root / "pandrator.worker.presence.json", paths.worker_presence)

    def test_worker_command_warns_when_another_live_worker_is_recorded(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = DataPaths.from_value(directory).ensure()
            paths.worker_presence.write_text(
                json.dumps({"pid": os.getpid(), "worker_id": "existing", "token": "existing"}),
                encoding="utf-8",
            )
            arguments = SimpleNamespace(
                data_dir=directory,
                command="worker",
                worker_id="second",
                once=True,
                poll_interval=0.01,
            )
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                result = command_worker(arguments)

            self.assertEqual(0, result)
            self.assertIn("Another Pandrator worker appears to be active", stderr.getvalue())
            self.assertEqual("existing", json.loads(paths.worker_presence.read_text(encoding="utf-8"))["worker_id"])

    def test_serve_database_warns_when_foreign_supervisor_is_live(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = DataPaths.from_value(directory).ensure()
            paths.instance_lock.write_text(
                json.dumps({"pid": os.getpid(), "instance_id": "foreign"}),
                encoding="utf-8",
            )
            arguments = SimpleNamespace(data_dir=directory, command="serve")
            stderr = io.StringIO()
            with mock.patch.dict(os.environ, {"PANDRATOR_SUPERVISOR_INSTANCE": ""}), redirect_stderr(stderr):
                _paths, database = _database(arguments)
            database.dispose()

            self.assertIn("owned by running Pandrator supervisor", stderr.getvalue())
            self.assertIn("Starting another web supervisor", stderr.getvalue())


class WorkerLivenessTests(unittest.TestCase):
    def test_record_proves_this_process_while_its_context_is_held(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = DataPaths.from_value(directory)
            liveness = worker_liveness_dir(paths.database)
            self.assertEqual(paths.root / "worker-liveness", liveness)

            with WorkerLiveness(liveness, "own-worker") as record:
                self.assertTrue(record.acquired)
                self.assertTrue(worker_is_alive(liveness, "own-worker"))
                self.assertFalse(worker_is_alive(liveness, "somebody-else"))
                payload = json.loads(record.path.read_text(encoding="utf-8"))
                self.assertEqual("own-worker", payload["worker_id"])
                self.assertEqual(socket.gethostname(), payload["host"])
                self.assertEqual(os.getpid(), payload["pid"])
                self.assertEqual(liveness_record_path(liveness, "own-worker"), record.path)
            self.assertFalse(worker_is_alive(liveness, "own-worker"))
            self.assertEqual([], list(liveness.glob("*.json")))

    def test_record_for_another_host_is_not_proof_of_life(self):
        # This process's own start time: only the host can disprove it.
        started_at = psutil.Process(os.getpid()).create_time()
        with tempfile.TemporaryDirectory() as directory:
            liveness = Path(directory) / "worker-liveness"
            write_liveness_record(
                liveness, "remote-worker", process_create_time=started_at
            )
            self.assertTrue(worker_is_alive(liveness, "remote-worker"))
            write_liveness_record(
                liveness,
                "remote-worker",
                host="another-host.invalid",
                process_create_time=started_at,
            )
            self.assertFalse(worker_is_alive(liveness, "remote-worker"))

    def test_record_for_a_mismatched_worker_id_is_not_proof_of_life(self):
        started_at = psutil.Process(os.getpid()).create_time()
        with tempfile.TemporaryDirectory() as directory:
            liveness = Path(directory) / "worker-liveness"
            # Under the expected worker's own name, naming another worker.
            path = liveness_record_path(liveness, "expected-worker", os.getpid())
            liveness.mkdir(parents=True)
            payload = {
                "worker_id": "expected-worker",
                "host": socket.gethostname(),
                "pid": os.getpid(),
                "process_create_time": started_at,
            }
            path.write_text(json.dumps(payload), encoding="utf-8")
            self.assertTrue(worker_is_alive(liveness, "expected-worker"))
            path.write_text(
                json.dumps({**payload, "worker_id": "other-worker"}), encoding="utf-8"
            )
            self.assertFalse(worker_is_alive(liveness, "expected-worker"))

    def test_record_of_a_finished_process_is_not_proof_of_life(self):
        finished = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1)"])
        try:
            # Its start time, taken while it ran: only its exit disproves it.
            started_at = psutil.Process(finished.pid).create_time()
        finally:
            finished.wait(timeout=60)
        with tempfile.TemporaryDirectory() as directory:
            liveness = Path(directory) / "worker-liveness"
            write_liveness_record(
                liveness,
                "exited-worker",
                pid=finished.pid,
                process_create_time=started_at,
            )
            self.assertFalse(worker_is_alive(liveness, "exited-worker"))

    def test_record_of_a_different_process_start_is_not_proof_of_life(self):
        started_at = psutil.Process(os.getpid()).create_time()
        with tempfile.TemporaryDirectory() as directory:
            liveness = Path(directory) / "worker-liveness"
            write_liveness_record(
                liveness,
                "reused-pid-worker",
                process_create_time=started_at + 60.0,
            )
            self.assertFalse(worker_is_alive(liveness, "reused-pid-worker"))
            write_liveness_record(
                liveness,
                "reused-pid-worker",
                process_create_time=started_at,
            )
            self.assertTrue(worker_is_alive(liveness, "reused-pid-worker"))

    def test_missing_or_unreadable_records_are_not_proof_of_life(self):
        with tempfile.TemporaryDirectory() as directory:
            liveness = Path(directory) / "worker-liveness"
            self.assertFalse(worker_is_alive(liveness, "absent-worker"))
            liveness.mkdir(parents=True)
            path = liveness_record_path(liveness, "garbage-worker")
            path.write_text("{not json", encoding="utf-8")
            self.assertFalse(worker_is_alive(liveness, "garbage-worker"))
            path.write_bytes(b"\xff\xfe\x00")
            self.assertFalse(worker_is_alive(liveness, "garbage-worker"))

    def test_release_keeps_a_record_another_owner_rewrote(self):
        with tempfile.TemporaryDirectory() as directory:
            liveness = Path(directory) / "worker-liveness"
            first = WorkerLiveness(liveness, "shared-worker")
            second = WorkerLiveness(liveness, "shared-worker")
            try:
                self.assertTrue(first.acquire())
                self.assertTrue(second.acquire())
                first.release()
                self.assertTrue(worker_is_alive(liveness, "shared-worker"))
            finally:
                second.release()
            self.assertFalse(worker_is_alive(liveness, "shared-worker"))

    def test_a_starting_worker_removes_records_dead_workers_left(self):
        with tempfile.TemporaryDirectory() as directory:
            liveness = Path(directory) / "worker-liveness"
            liveness.mkdir()
            host = socket.gethostname()
            exited = subprocess.Popen([sys.executable, "-c", "pass"])
            exited.wait()
            dead = liveness / "dead.json"
            dead.write_text(json.dumps({"worker_id": "dead", "host": host, "pid": exited.pid}))
            foreign = liveness / "foreign.json"
            foreign.write_text(json.dumps({"worker_id": "far", "host": host + "-elsewhere", "pid": exited.pid}))
            with WorkerLiveness(liveness, "other-live") as other:
                with WorkerLiveness(liveness, "starting"):
                    self.assertFalse(dead.exists())
                    self.assertTrue(foreign.exists())
                    self.assertTrue(other.path.exists())

    def test_a_clock_step_does_not_disprove_a_live_worker(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch("pandrator.web.process_guard._boot_id", return_value="boot-a"),
        ):
            liveness = Path(directory) / "worker-liveness"
            with WorkerLiveness(liveness, "stepped") as record:
                payload = json.loads(record.path.read_text(encoding="utf-8"))
                # The absolute start moved with the clock; the start measured
                # from boot did not.
                payload["process_create_time"] += 120
                record.path.write_text(json.dumps(payload), encoding="utf-8")
                self.assertTrue(worker_is_alive(liveness, "stepped"))
                # A different process (a reused pid) matches neither.
                payload["process_started_after_boot"] += 120
                record.path.write_text(json.dumps(payload), encoding="utf-8")
                self.assertFalse(worker_is_alive(liveness, "stepped"))

    def test_a_record_from_an_earlier_boot_is_not_proof_of_life(self):
        with tempfile.TemporaryDirectory() as directory:
            liveness = Path(directory) / "worker-liveness"
            with mock.patch("pandrator.web.process_guard._boot_id", return_value="boot-a"):
                record = WorkerLiveness(liveness, "rebooted")
                self.assertTrue(record.acquire())
            try:
                payload = json.loads(record.path.read_text(encoding="utf-8"))
                self.assertEqual("boot-a", payload["boot_id"])
                # A record of an earlier boot is refused even when the pid's
                # start time happens to match it.
                with mock.patch("pandrator.web.process_guard._boot_id", return_value="boot-b"):
                    self.assertFalse(worker_is_alive(liveness, "rebooted"))
                with mock.patch("pandrator.web.process_guard._boot_id", return_value="boot-a"):
                    self.assertTrue(worker_is_alive(liveness, "rebooted"))
                # After a restart another process got the pid and started at
                # the same offset from boot; only its absolute start differs.
                payload["process_create_time"] += 86_400
                record.path.write_text(json.dumps(payload), encoding="utf-8")
                with mock.patch("pandrator.web.process_guard._boot_id", return_value="boot-b"):
                    self.assertFalse(worker_is_alive(liveness, "rebooted"))
                with mock.patch("pandrator.web.process_guard._boot_id", return_value=None):
                    self.assertFalse(worker_is_alive(liveness, "rebooted"))
                del payload["boot_id"]
                record.path.write_text(json.dumps(payload), encoding="utf-8")
                with mock.patch("pandrator.web.process_guard._boot_id", return_value="boot-a"):
                    self.assertFalse(worker_is_alive(liveness, "rebooted"))
            finally:
                record.release()

    @unittest.skipIf(sys.platform == "win32", "Windows has no unreaped child state")
    def test_an_exited_worker_its_parent_has_not_reaped_is_not_proof_of_life(self):
        exited = subprocess.Popen([sys.executable, "-c", "pass"])
        try:
            process = psutil.Process(exited.pid)
            started_at = process.create_time()
            deadline = time.monotonic() + 60
            # Not waited for, so it stays a zombie with its pid and start time.
            while process.status() != psutil.STATUS_ZOMBIE:
                self.assertLess(time.monotonic(), deadline, "the child never exited")
                time.sleep(0.05)
            self.assertEqual(started_at, process.create_time())
            with tempfile.TemporaryDirectory() as directory:
                liveness = Path(directory) / "worker-liveness"
                write_liveness_record(
                    liveness,
                    "unreaped",
                    pid=exited.pid,
                    process_create_time=started_at,
                )
                self.assertFalse(worker_is_alive(liveness, "unreaped"))
        finally:
            exited.wait(timeout=60)

    def test_a_record_without_a_start_identity_is_not_proof_of_life(self):
        with tempfile.TemporaryDirectory() as directory:
            liveness = Path(directory) / "worker-liveness"
            write_liveness_record(liveness, "no-start")
            self.assertFalse(worker_is_alive(liveness, "no-start"))

    def test_an_unreadable_record_does_not_stop_a_worker_starting(self):
        with tempfile.TemporaryDirectory() as directory:
            liveness = Path(directory) / "worker-liveness"
            liveness.mkdir()
            (liveness / "broken.json").write_bytes(b"\xff\xfe not json")
            with WorkerLiveness(liveness, "starting") as record:
                self.assertTrue(record.acquired)
                self.assertTrue(worker_is_alive(liveness, "starting"))

    def test_each_process_under_one_id_keeps_its_own_record(self):
        with tempfile.TemporaryDirectory() as directory:
            liveness = Path(directory) / "worker-liveness"
            other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            try:
                write_liveness_record(
                    liveness,
                    "shared",
                    pid=other.pid,
                    process_create_time=psutil.Process(other.pid).create_time(),
                )
                with WorkerLiveness(liveness, "shared"):
                    self.assertTrue(
                        worker_is_alive(liveness, "shared", excluding_pid=os.getpid())
                    )
                # Leaving removed only this process's record.
                self.assertTrue(worker_is_alive(liveness, "shared"))
            finally:
                other.kill()
                other.wait()
            self.assertFalse(worker_is_alive(liveness, "shared"))


if __name__ == "__main__":
    unittest.main()
