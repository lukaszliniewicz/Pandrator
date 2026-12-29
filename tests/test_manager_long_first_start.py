"""The first start of an engine installs its packages, for minutes or half an hour."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import psutil

from pandrator_manager import runtime_specs
from pandrator_manager.api import create_api
from pandrator_manager.application import create_application
from pandrator_manager.context import CancellationToken, WorkspaceLayout
from pandrator_manager.errors import CancellationRequested
from pandrator_manager.models import (
    HealthProbeSpec,
    HealthResult,
    HealthState,
    ManagedProcessSpec,
)
from pandrator_manager.runtime_specs import pandrator_runtime_specs, silero_runtime_spec
from pandrator_manager.supervisor import ProcessSupervisor, runtime

SECRET = "m" * 43


@contextmanager
def _writing(bytes_per_second: float):
    """Every process seems to write that much, whatever the disk really does.

    What the system counts depends on the file system: nothing on one in memory.
    """

    began = time.monotonic()

    def io_counters(_process) -> SimpleNamespace:
        return SimpleNamespace(write_bytes=int((time.monotonic() - began) * bytes_per_second))

    with (
        mock.patch.object(psutil.Process, "io_counters", io_counters, create=True),
        mock.patch.object(runtime, "WRITTEN_SAMPLE_SECONDS", 0.2),
    ):
        yield


class _FixtureEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.application = create_application(self.folder)
        self.supervisor = ProcessSupervisor(
            self.application.context,
            self.application.store,
            manager_instance_id="long-start",
        )
        self.addCleanup(self.supervisor.shutdown, stop_children=True)

    def _register(
        self, script: str, *, limit: float = 60, temporary: Path | None = None
    ) -> None:
        # Port 9 answers nobody, so the service never becomes ready.
        self.supervisor.register(
            ManagedProcessSpec(
                service_id="tts.fixture",
                component_id="fixture",
                label="Fixture engine",
                executable=sys.executable,
                arguments=("-c", script),
                cwd=str(self.folder),
                environment={} if temporary is None else {"TEMP": str(temporary)},
                # Windows takes two seconds to say that nobody is there.
                readiness=HealthProbeSpec(
                    kind="tcp", host="127.0.0.1", port=9, timeout_seconds=0.2
                ),
                startup_timeout_seconds=limit,
            )
        )


class LongFirstStartTests(_FixtureEngine):
    def _start(self, cancellation: CancellationToken) -> tuple[threading.Thread, list]:
        errors: list[BaseException] = []

        def start() -> None:
            try:
                self.supervisor.start("tts.fixture", cancellation=cancellation)
            except BaseException as error:
                errors.append(error)

        thread = threading.Thread(target=start, daemon=True)
        # It writes to the database, which Windows does not delete meanwhile.
        self.addCleanup(thread.join, 20)
        self.addCleanup(cancellation.request)
        thread.start()
        deadline = time.monotonic() + 10
        while not any(s.process for s in self.application.store.list_services()):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        return thread, errors

    def test_every_page_of_the_manager_answers_while_an_engine_installs(self) -> None:
        self._register("import time; time.sleep(120)")
        client = create_api(
            self.application, self.supervisor, client_secret=SECRET
        ).test_client()
        self._start(CancellationToken())

        answers: dict[str, object] = {}

        def read() -> None:
            for path in ("/v1/application", "/v1/services", "/v1/logs?service_id=tts.fixture"):
                answers[path] = client.get(
                    path, headers={"Authorization": f"Bearer {SECRET}"}
                ).get_json()

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        reader.join(15)

        self.assertFalse(reader.is_alive(), f"still waiting after {sorted(answers)}")
        (service,) = answers["/v1/services"]["items"]
        self.assertEqual("starting", service["health"]["state"])
        self.assertIsNotNone(service["process"])

    def test_cancelling_an_installation_ends_the_start(self) -> None:
        self._register("import time; time.sleep(120)")
        cancellation = CancellationToken()
        thread, errors = self._start(cancellation)
        (service,) = self.application.store.list_services()
        assert service.process is not None

        cancellation.request()
        thread.join(15)

        self.assertFalse(thread.is_alive())
        self.assertIsInstance(errors[0], CancellationRequested)
        self.assertFalse(psutil.pid_exists(service.process.pid))

    def test_a_start_that_still_installs_may_pass_its_limit(self) -> None:
        # Three seconds of installing with a limit of one, then the end.
        self._register("import time; time.sleep(4); raise SystemExit(7)", limit=1)
        with (
            _writing(20_000_000),
            mock.patch.object(runtime, "STARTUP_LIMIT_FACTOR", 60),
            self.assertRaisesRegex(RuntimeError, "exit code 7"),
        ):
            self.supervisor.start("tts.fixture")

    def test_a_start_that_does_nothing_ends_at_its_limit(self) -> None:
        self._register("import time; time.sleep(120)", limit=1)
        started = time.monotonic()
        with _writing(0), self.assertRaisesRegex(
            RuntimeError, "did not answer within 1 second of its start"
        ):
            self.supervisor.start("tts.fixture")
        self.assertLess(time.monotonic() - started, 20)
        (service,) = self.application.store.list_services()
        self.assertEqual(HealthState.FAILED, service.health.state)

    def test_a_start_that_installs_says_how_much_it_has_written(self) -> None:
        self._register("import time; time.sleep(4)")
        said: list[tuple[str, int]] = []
        with _writing(50_000_000), self.assertRaises(RuntimeError):
            self.supervisor.start("tts.fixture", report=lambda *what: said.append(what))
        self.assertTrue(said)
        for line, written in said:
            self.assertGreaterEqual(written, 20_000_000)
            phase, _, reached = line.partition(": ")
            self.assertEqual("Fixture engine is setting itself up at its first start", phase)
            self.assertGreaterEqual(int(reached.split(" MB")[0]), 20)


    def test_a_cancellation_during_the_last_question_still_counts(self) -> None:
        self._register("import time; time.sleep(120)")
        cancellation = CancellationToken()

        def ready(_spec) -> HealthResult:
            cancellation.request()
            return HealthResult(state=HealthState.HEALTHY, service_id="tts.fixture")

        with (
            mock.patch("pandrator_manager.supervisor.runtime.probe_health", ready),
            self.assertRaises(CancellationRequested),
        ):
            self.supervisor.start("tts.fixture", cancellation=cancellation)

    def test_a_start_that_was_cancelled_before_launches_nothing(self) -> None:
        self._register("import time; time.sleep(120)")
        cancellation = CancellationToken()
        cancellation.request()
        with (
            mock.patch.object(runtime.subprocess, "Popen") as launched,
            self.assertRaises(CancellationRequested),
        ):
            self.supervisor.start("tts.fixture", cancellation=cancellation)
        launched.assert_not_called()

    def test_what_an_ended_installation_unpacked_goes_with_it(self) -> None:
        folder = self.application.context.layout.temporary / "tts.fixture"
        (folder / "left-before").mkdir(parents=True)
        self._register("import time; time.sleep(120)", temporary=folder)
        cancellation = CancellationToken()
        thread, _errors = self._start(cancellation)
        self.assertEqual([], list(folder.iterdir()))
        (folder / "pip-unpack").mkdir()

        cancellation.request()
        thread.join(15)
        self.assertFalse(folder.exists())

    def test_closing_the_manager_ends_a_restart_of_its_own(self) -> None:
        self._register("import time; time.sleep(120)")
        spec = self.supervisor.spec("tts.fixture")
        assert spec is not None
        self.supervisor._schedule_restart(spec, 0, reason="ended")
        self.supervisor._pending["tts.fixture"].due_monotonic = 0
        self.supervisor.monitor_interval_seconds = 0.05
        self.supervisor.start_monitoring()
        deadline = time.monotonic() + 10
        while not any(s.process for s in self.application.store.list_services()):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        started = time.monotonic()
        self.supervisor.shutdown(stop_children=True)
        self.assertLess(time.monotonic() - started, 20)
        self.assertFalse(self.supervisor._pending)


class StartFailureTests(_FixtureEngine):
    def _register_script(
        self,
        script: str,
        *,
        executable: str | None = None,
        component_id: str = "fixture",
        label: str = "Fixture engine",
        kind: str = "tcp",
        limit: float = 10,
    ) -> None:
        self.supervisor.register(
            ManagedProcessSpec(
                service_id="tts.fixture",
                component_id=component_id,
                label=label,
                executable=executable or sys.executable,
                arguments=("-c", script) if executable is None else (),
                cwd=str(self.folder),
                readiness=(
                    HealthProbeSpec(
                        kind="tcp", host="127.0.0.1", port=9, timeout_seconds=0.2
                    )
                    if kind == "tcp"
                    else HealthProbeSpec(kind="none")
                ),
                startup_timeout_seconds=limit,
            )
        )

    def test_a_start_that_finds_no_program_names_it(self) -> None:
        self._register_script(
            "",
            executable="audiocpp_server.exe",
            component_id="audio_cpp",
            label="Local speech models (audio.cpp)",
        )
        expected = (
            "audiocpp_server.exe is missing. An antivirus program may have removed it. "
            "Repair audio.cpp on the Manager's page."
        )
        with self.assertRaises(RuntimeError) as raised:
            self.supervisor.start("tts.fixture")
        self.assertEqual(expected, str(raised.exception))
        (service,) = self.application.store.list_services()
        self.assertEqual(expected, service.failure)
        self.assertEqual(HealthState.FAILED, service.health.state)
        self.assertIsNone(service.process)
        self.assertIsNone(service.exit_code)
        self.assertIsNone(service.exit_signal)
        from pandrator_manager.failures import explain

        explanation = explain(raised.exception, folder=self.folder)
        self.assertIsNotNone(explanation)
        assert explanation is not None
        self.assertEqual(expected, explanation.explanation)

        client = create_api(
            self.application, self.supervisor, client_secret=SECRET
        ).test_client()
        listing = client.get(
            "/v1/services", headers={"Authorization": f"Bearer {SECRET}"}
        ).get_json()["items"]
        self.assertEqual(expected, listing[0]["failure"])
        response = client.post(
            "/v1/runtime/start",
            headers={
                "Authorization": f"Bearer {SECRET}",
                "Idempotency-Key": "start-missing-program",
            },
            json={"service_ids": ["tts.fixture"]},
        )
        self.assertEqual(409, response.status_code)
        self.assertEqual(expected, response.get_json()["error"]["message"])

    def test_a_program_that_ends_names_its_exit_code_and_what_it_said(self) -> None:
        self._register_script(
            "import sys\nprint('dns error: no route to the package server', flush=True)\n"
            "sys.exit(1)\n"
        )
        with self.assertRaises(RuntimeError) as raised:
            self.supervisor.start("tts.fixture")
        sentence = str(raised.exception)
        self.assertIn("Fixture engine stopped during its start (exit code 1).", sentence)
        self.assertIn("It says:", sentence)
        self.assertIn("dns error", sentence)
        (service,) = self.application.store.list_services()
        self.assertEqual(sentence, service.failure)
        self.assertEqual(1, service.exit_code)
        self.assertIsNone(service.exit_signal)

    @unittest.skipIf(os.name == "nt", "signals are not named on Windows")
    def test_a_program_that_ends_with_a_signal_names_the_signal(self) -> None:
        self._register_script(
            "import os, signal\nos.kill(os.getpid(), signal.SIGSEGV)\n"
        )
        with self.assertRaises(RuntimeError) as raised:
            self.supervisor.start("tts.fixture")
        sentence = str(raised.exception)
        self.assertIn(
            "Fixture engine stopped during its start (SIGSEGV: it crashed).",
            sentence,
        )
        (service,) = self.application.store.list_services()
        self.assertEqual(sentence, service.failure)
        self.assertEqual("SIGSEGV", service.exit_signal)
        self.assertIsNone(service.exit_code)

    def test_a_start_that_says_nothing_reports_the_silence_at_twenty_and_sixty(self) -> None:
        self._register_script("import time; time.sleep(120)", limit=60)
        cancellation = CancellationToken()
        said: list[str] = []
        errors: list[BaseException] = []

        def start() -> None:
            try:
                self.supervisor.start(
                    "tts.fixture",
                    cancellation=cancellation,
                    report=lambda detail, _written: said.append(detail),
                )
            except BaseException as error:
                errors.append(error)

        with (
            mock.patch.object(runtime, "START_SILENCE_SECONDS", 0.5),
            mock.patch.object(runtime, "START_SILENCE_MINUTE_SECONDS", 2.5),
        ):
            thread = threading.Thread(target=start, daemon=True)
            self.addCleanup(thread.join, 20)
            self.addCleanup(cancellation.request)
            thread.start()
            deadline = time.monotonic() + 10
            while not any("minute" in line for line in said):
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)
            cancellation.request()
            thread.join(30)
        self.assertIn("Fixture engine is starting", said)
        self.assertIn(
            "Fixture engine is still starting. "
            "Loading a large model can take a few minutes.",
            said,
        )
        self.assertLess(
            said.index("Fixture engine is starting"),
            said.index(
                "Fixture engine is still starting. "
                "Loading a large model can take a few minutes."
            ),
        )
        self.assertIsInstance(errors[0], CancellationRequested)

    def test_a_start_that_has_been_installing_says_nothing_arrived(self) -> None:
        self._register_script("import time; time.sleep(120)", limit=60)
        cancellation = CancellationToken()
        said: list[str] = []
        errors: list[BaseException] = []

        def start() -> None:
            try:
                self.supervisor.start(
                    "tts.fixture",
                    cancellation=cancellation,
                    report=lambda detail, _written: said.append(detail),
                )
            except BaseException as error:
                errors.append(error)

        counters = SimpleNamespace(write_bytes=25_000_000)
        with (
            mock.patch.object(
                psutil.Process, "io_counters", lambda _process: counters, create=True
            ),
            mock.patch.object(runtime, "WRITTEN_SAMPLE_SECONDS", 0.1),
            mock.patch.object(runtime, "START_SILENCE_SECONDS", 0.5),
            mock.patch.object(runtime, "START_SILENCE_MINUTE_SECONDS", 2.5),
        ):
            thread = threading.Thread(target=start, daemon=True)
            self.addCleanup(thread.join, 20)
            self.addCleanup(cancellation.request)
            thread.start()
            deadline = time.monotonic() + 10
            while not any(
                line == "Nothing has arrived for a minute." for line in said
            ):
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)
            cancellation.request()
            thread.join(30)
        self.assertIn("Nothing has arrived for 20 seconds.", said)
        self.assertIn("Nothing has arrived for a minute.", said)
        self.assertLess(
            said.index("Nothing has arrived for 20 seconds."),
            said.index("Nothing has arrived for a minute."),
        )
        self.assertIsInstance(errors[0], CancellationRequested)

    def test_a_start_that_runs_into_its_limit_names_the_real_limit(self) -> None:
        self._register_script("", limit=15 * 60)
        spec = self.supervisor.spec("tts.fixture")
        assert spec is not None
        self.assertEqual(
            "Fixture engine did not answer within 15 minutes of its start.",
            self.supervisor._stopped_sentence(
                spec,
                during_start=True,
                exit_code=None,
                exit_signal=None,
                log_path=None,
            ),
        )

    def test_windows_status_codes_are_shown_as_people_find_them(self) -> None:
        self._register_script("")
        spec = self.supervisor.spec("tts.fixture")
        assert spec is not None
        cases = {
            0xC0000135: "a file it needs is missing",
            0xC0000005: "it crashed",
            0xC000007B: "it is not made for this computer",
            0xC000001D: "this processor lacks an instruction it needs",
        }
        for code, words in cases.items():
            with self.subTest(code=f"0x{code:08X}"):
                self.assertEqual(
                    f"Fixture engine stopped during its start "
                    f"(exit code 0x{code:08X}: {words}).",
                    self.supervisor._stopped_sentence(
                        spec,
                        during_start=True,
                        exit_code=code,
                        exit_signal=None,
                        log_path=None,
                    ),
                )
        self.assertEqual(
            "Fixture engine stopped during its start (exit code 0xC0009999).",
            self.supervisor._stopped_sentence(
                spec,
                during_start=True,
                exit_code=0xC0009999,
                exit_signal=None,
                log_path=None,
            ),
        )

    def test_signals_that_name_a_reason_keep_the_signal_name(self) -> None:
        self._register_script("")
        spec = self.supervisor.spec("tts.fixture")
        assert spec is not None
        cases = {
            "SIGILL": "this processor lacks an instruction it needs",
            "SIGKILL": "the system ended it, often because memory ran out",
        }
        for name, words in cases.items():
            with self.subTest(signal=name):
                self.assertEqual(
                    f"Fixture engine stopped during its start ({name}: {words}).",
                    self.supervisor._stopped_sentence(
                        spec,
                        during_start=True,
                        exit_code=None,
                        exit_signal=name,
                        log_path=None,
                    ),
                )

    def test_a_jump_of_the_clock_does_not_end_a_first_start(self) -> None:
        self.supervisor.register(
            ManagedProcessSpec(
                service_id="tts.fixture",
                component_id="fixture",
                label="Fixture engine",
                executable=sys.executable,
                arguments=("-c", "import time; time.sleep(120)"),
                cwd=str(self.folder),
                readiness=HealthProbeSpec(kind="none"),
                startup_timeout_seconds=60,
            )
        )
        real_monotonic = time.monotonic
        began = real_monotonic()
        jumped = {"done": False}

        def clock() -> float:
            now = real_monotonic()
            if not jumped["done"] and now - began >= 0.05:
                jumped["done"] = True
                return now + 3600.0
            return now

        errors: list[BaseException] = []

        def start() -> None:
            try:
                self.supervisor.start("tts.fixture")
            except BaseException as error:
                errors.append(error)

        with mock.patch.object(runtime.time, "monotonic", clock):
            thread = threading.Thread(target=start, daemon=True)
            self.addCleanup(thread.join, 20)
            thread.start()
            thread.join(20)
        self.assertFalse(thread.is_alive())
        self.assertEqual([], errors)
        self.assertIsNotNone(self.supervisor.snapshot()[0].process)
        self.supervisor.stop("tts.fixture")

    def test_a_service_without_a_probe_must_live_before_it_is_healthy(self) -> None:
        self._register_script(
            "import time; time.sleep(0.3); raise SystemExit(4)",
            kind="none",
        )
        with self.assertRaises(RuntimeError) as raised:
            self.supervisor.start("tts.fixture")
        self.assertIn("exit code 4", str(raised.exception))


class EndingAStartTests(_FixtureEngine):
    """A start that someone asked for directly, outside an installation."""

    def setUp(self) -> None:
        super().setUp()
        self._register("import time; time.sleep(120)")
        self.closing = threading.Event()
        self.closed = mock.Mock()
        self.client = create_api(
            self.application,
            self.supervisor,
            client_secret=SECRET,
            shutdown_callback=self.closed,
            shutdown_event=self.closing,
        )
        self.answers: dict[str, tuple[int, dict]] = {}
        self.looked_up: list[str] = []
        answered = self.application.store.api_idempotency_result

        def look_up(key: str, payload: dict):
            self.looked_up.append(key)
            return answered(key, payload)

        self.enterContext(
            mock.patch.object(self.application.store, "api_idempotency_result", look_up)
        )
        self.starting = self._post("start", "/v1/runtime/start", {"service_ids": ["tts.fixture"]})
        deadline = time.monotonic() + 10
        while not any(s.process for s in self.application.store.list_services()):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)

    def _post(self, key: str, path: str, body: dict | None = None) -> threading.Thread:
        def post() -> None:
            response = self.client.test_client().post(
                path,
                json=body or {},
                headers={"Authorization": f"Bearer {SECRET}", "Idempotency-Key": key},
            )
            self.answers[key] = (response.status_code, response.get_json())

        thread = threading.Thread(target=post, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 20)
        self.addCleanup(self.closing.set)
        return thread

    def _let_arrive(self, key: str, times: int = 1) -> None:
        """Until a request has been looked at; what it ends, it ends right after."""

        deadline = time.monotonic() + 20
        while self.looked_up.count(key) < times:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        time.sleep(0.5)

    def test_a_manager_that_starts_something_does_not_close_when_asked_only_if_idle(self) -> None:
        self._post("polite", "/v1/runtime/stop-manager", {"only_when_idle": True}).join(20)
        self.assertEqual(409, self.answers["polite"][0])
        self.closed.assert_not_called()

    def test_cancelling_and_closing_do_not_wait_for_the_start(self) -> None:
        with mock.patch.object(self.application.store, "request_cancellation") as cancel:
            for key, path in (
                ("cancel", "/v1/operations/some-operation/cancel"),
                ("cancel", "/v1/operations/some-operation/cancel"),
                ("close", "/v1/runtime/stop-manager"),
                ("close", "/v1/runtime/stop-manager"),
            ):
                self._post(key, path).join(30)
                self.assertEqual(200, self.answers.pop(key, (None, {}))[0], path)
        # The repeated request got the first answer.
        cancel.assert_called_once_with("some-operation")
        self.closed.assert_called_once_with()
        self.assertTrue(self.starting.is_alive())

    def test_stopping_the_service_ends_its_start(self) -> None:
        (service,) = self.application.store.list_services()
        assert service.process is not None
        self._post("other", "/v1/application/stop")
        self._let_arrive("other")
        self.assertTrue(self.starting.is_alive())

        self._post("stop", "/v1/runtime/stop", {"service_ids": ["fixture"]}).join(20)
        self.starting.join(30)

        self.assertEqual(200, self.answers["stop"][0])
        self.assertEqual(409, self.answers["start"][0])
        self.assertIn("stopped before", self.answers["start"][1]["error"]["message"])
        self.assertFalse(psutil.pid_exists(service.process.pid))

    def test_a_refused_request_ends_nothing(self) -> None:
        self._post(
            "stop", "/v1/runtime/stop", {"service_ids": ["tts.fixture", "no-such-engine"]}
        )
        self._let_arrive("stop")
        self.assertTrue(self.starting.is_alive())

    def test_a_stop_ends_only_what_ran_when_it_arrived(self) -> None:
        body = {"service_ids": ["tts.fixture"]}
        self._post("stop", "/v1/runtime/stop", body).join(20)
        self.starting.join(30)
        self.assertEqual(200, self.answers["stop"][0])

        again = self._post("start-again", "/v1/runtime/start", body)
        deadline = time.monotonic() + 10
        while not any(s.process for s in self.application.store.list_services()):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        self._post("stop", "/v1/runtime/stop", body).join(10)
        time.sleep(0.5)
        self.assertTrue(again.is_alive())

    def test_a_repeated_stop_that_overtakes_its_answer_ends_nothing_more(self) -> None:
        body = {"service_ids": ["tts.fixture"]}
        first = {s.process.pid for s in self.application.store.list_services() if s.process}
        again = self._post("start-again", "/v1/runtime/start", body)
        time.sleep(0.3)
        self._post("stop", "/v1/runtime/stop", body)
        self.starting.join(30)
        deadline = time.monotonic() + 10
        while not any(
            s.process and s.process.pid not in first
            for s in self.application.store.list_services()
        ):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)

        times = self.looked_up.count("stop") + 1
        self._post("stop", "/v1/runtime/stop", body)
        self._let_arrive("stop", times)
        self.assertTrue(again.is_alive())

    def test_closing_the_manager_ends_the_start(self) -> None:
        self.closing.set()
        self.starting.join(15)
        self.assertFalse(self.starting.is_alive())


class CachesInTheChosenFolderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.layout = WorkspaceLayout.from_value(self.folder / "chosen")
        self.profile = self.folder / "profile" / "pkgs"
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop("PIXI_CACHE_DIR", None)
        os.environ.pop("RATTLER_CACHE_DIR", None)
        os.environ.pop("HF_HUB_CACHE", None)

    def _installed_from(self, packages: Path) -> None:
        source = packages / "python-3.11.15-build"
        source.mkdir(parents=True)
        records = self.layout.app_versions / "one/.pixi/envs/default/conda-meta"
        records.mkdir(parents=True)
        (records / "python-3.11.15-build.json").write_text(
            json.dumps({"link": {"source": str(source), "type": 1}}), encoding="utf-8"
        )

    def _package_folder(self) -> str | None:
        (folder,) = {
            spec.environment.get("PIXI_CACHE_DIR")
            for spec in pandrator_runtime_specs(self.layout)
        }
        return folder

    def test_an_installation_from_the_profile_on_the_same_drive_stays_there(self) -> None:
        self._installed_from(self.profile)
        # An engine has used the folder already; that says nothing about Pandrator.
        (self.layout.cache / "pixi").mkdir(parents=True)
        self.assertIsNone(self._package_folder())

    def test_an_installation_from_the_profile_on_another_drive_moves(self) -> None:
        self._installed_from(self.profile)
        with mock.patch.object(runtime_specs, "_on_one_drive", return_value=False):
            self.assertEqual(str(self.layout.cache / "pixi"), self._package_folder())

    def test_an_installation_whose_packages_were_deleted_moves(self) -> None:
        self._installed_from(self.profile)
        shutil.rmtree(self.profile)
        self.assertEqual(str(self.layout.cache / "pixi"), self._package_folder())

    def test_an_installation_from_the_folder_stays_there(self) -> None:
        self._installed_from(self.layout.cache / "pixi" / "cache" / "pkgs")
        self.assertEqual(str(self.layout.cache / "pixi"), self._package_folder())

    def test_a_place_the_user_has_chosen_is_kept(self) -> None:
        for name in ("PIXI_CACHE_DIR", "RATTLER_CACHE_DIR"):
            with self.subTest(name=name), mock.patch.dict(os.environ, {name: "/somewhere"}):
                self.assertIsNone(self._package_folder())
                self.assertNotIn(
                    "PIXI_CACHE_DIR", silero_runtime_spec(self.layout).environment
                )

    def test_packages_and_models_stay_in_the_chosen_folder(self) -> None:
        folder, layout = self.layout.root, self.layout
        for spec in (*pandrator_runtime_specs(layout), silero_runtime_spec(layout)):
            with self.subTest(service=spec.service_id):
                self.assertTrue(
                    Path(spec.environment["PIXI_CACHE_DIR"]).is_relative_to(folder)
                )
        for spec in pandrator_runtime_specs(layout):
            with self.subTest(service=spec.service_id):
                self.assertTrue(
                    Path(spec.environment["HF_HUB_CACHE"]).is_relative_to(folder)
                )
                # It would take the user's Hugging Face token out of reach.
                self.assertNotIn("HF_HOME", spec.environment)
        with mock.patch.dict(os.environ, {"HF_HUB_CACHE": "/models"}):
            for spec in pandrator_runtime_specs(layout):
                self.assertNotIn("HF_HUB_CACHE", spec.environment)


if __name__ == "__main__":
    unittest.main()
