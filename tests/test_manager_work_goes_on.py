"""Pandrator and its engines go on working while the Manager downloads beside them."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from dulwich import porcelain

from pandrator.web.db.database import Database, upgrade_database
from pandrator.web.db.models import Job
from pandrator.web.jobs.jobs import JobQueue
from pandrator_manager import daemon
from pandrator_manager.api import create_api
from pandrator_manager.application import create_application
from pandrator_manager.components import ComponentRegistry
from pandrator_manager.components.builtin import MarkerComponentDriver
from pandrator_manager.components.slots import active_component_path, component_pointer
from pandrator_manager.models import (
    ComponentDefinition,
    DesiredComponentState,
    ManagedProcessSpec,
    OperationKind,
    OperationState,
    TaskState,
)
from pandrator_manager.operations import OperationEngine, activation_tasks
from pandrator_manager.operations import engine as engine_module
from pandrator_manager.operations.handlers import FilesystemTaskHandler
from pandrator_manager.release_tags import ReleaseTag
from pandrator_manager.runtime_specs import PANDRATOR_API_SERVICE, PANDRATOR_WORKER_SERVICE
from pandrator_manager.supervisor import ProcessSupervisor
from tests import test_manager_application_recovery as application_recovery
from tests.manager_sentence_model import have_sentence_model

ENGINE = "tts.xtts"
NARRATION = ["session:one", "service:tts:xtts"]
CLOUD_NARRATION = ["session:two", "service:tts:openai"]
PATIENCE = 60
ACTIVE = {OperationState.QUEUED, OperationState.RUNNING, OperationState.ROLLING_BACK}


class PowerCut(BaseException):
    """Ends the thread that works, as a power cut does: nothing is tidied up."""


class Handler(FilesystemTaskHandler):
    """The real tasks, with a place to wait or to lose power in one of them."""

    def __init__(self, kind: str = "", *, cut: str = "") -> None:
        super().__init__()
        self.kind = kind
        self.cut = cut
        self.reached = threading.Event()
        self.go_on = threading.Event()

    def execute(self, execution, task):
        if task.kind != self.kind:
            return super().execute(execution, task)
        if self.cut == "before":
            raise PowerCut()
        if self.cut == "after":
            super().execute(execution, task)
            raise PowerCut()
        self.reached.set()
        while not self.go_on.wait(0.05):
            execution.check_cancelled()
        return super().execute(execution, task)


class WorkGoesOnTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.repository = self.base / "origin"
        porcelain.init(str(self.repository))
        self._release("one")
        self.registry = ComponentRegistry(
            (
                ComponentDefinition(
                    id="xtts",
                    label="Stand-in engine",
                    driver="marker",
                    repo_url=str(self.repository),
                    source_markers=("marker.txt",),
                    owned_paths=("services/xtts",),
                    resource_locks=("component:xtts",),
                    service_key=ENGINE,
                ),
                ComponentDefinition(
                    id="pandrator",
                    label="Pandrator",
                    driver="marker",
                    repo_url=str(self.repository),
                    source_markers=("marker.txt",),
                    owned_paths=("app",),
                    resource_locks=("component:pandrator",),
                ),
            ),
            (MarkerComponentDriver(),),
        )
        looks = mock.patch.object(engine_module, "WORK_LOOK_SECONDS", 0.05)
        looks.start()
        self.addCleanup(looks.stop)
        self.supervisors: list[ProcessSupervisor] = []
        self.addCleanup(self._stop_everything)
        self._open()
        library = self.application.context.layout.data / "pandrator.sqlite3"
        library.parent.mkdir(parents=True, exist_ok=True)
        upgrade_database(library)
        self.database = Database(library)
        self.addCleanup(self.database.dispose)
        self.jobs = JobQueue(self.database)
        # The first version of the engine, and Pandrator, both running.
        installed = self._submit(
            OperationKind.INSTALL, DesiredComponentState(options={"start_after_install": True})
        )
        self._engine()._execute(installed)
        self.assertEqual(self._operation(installed).state, OperationState.SUCCEEDED)
        for service in (PANDRATOR_API_SERVICE, PANDRATOR_WORKER_SERVICE):
            self.supervisor.register(self._program(service))
            self.supervisor.start(service)
        self.first_process = self._process(ENGINE)
        self.assertIsNotNone(self.first_process)
        self._release("two")

    def _release(self, contents: str) -> None:
        (self.repository / "marker.txt").write_text(contents, encoding="utf-8")
        porcelain.add(str(self.repository), paths=["marker.txt"])
        person = b"Fixture <fixture@example.invalid>"
        porcelain.commit(
            str(self.repository), message=contents.encode(), author=person, committer=person
        )
        number = len(porcelain.tag_list(str(self.repository)))
        porcelain.tag_create(str(self.repository), f"v.0.1.{number}".encode())

    def _open(self) -> None:
        self.application = create_application(self.base / "workspace", registry=self.registry)
        have_sentence_model(self.application.context.layout)
        self.supervisor = ProcessSupervisor(
            self.application.context,
            self.application.store,
            manager_instance_id=str(uuid.uuid4()),
        )
        self.supervisors.append(self.supervisor)

    def _stop_everything(self) -> None:
        for supervisor in self.supervisors:
            supervisor.shutdown(stop_children=True)

    def _lose_power(self) -> None:
        """Every program is gone; what the database said last is still there."""

        for runtime in list(self.supervisor._runtime.values()):
            assert runtime.process is not None
            runtime.process.kill()
            runtime.process.wait(timeout=30)
        self.supervisor.shutdown(stop_children=False)
        self._open()
        for service in (PANDRATOR_API_SERVICE, PANDRATOR_WORKER_SERVICE, ENGINE):
            self.supervisor.register(self._program(service))

    def _program(self, service: str) -> ManagedProcessSpec:
        active = active_component_path(self.application.context.layout, "xtts")
        return ManagedProcessSpec(
            service_id=service,
            component_id="xtts" if service == ENGINE else "pandrator",
            label=service,
            executable=sys.executable,
            arguments=("-c", "import time; time.sleep(600)"),
            cwd=str(active if service == ENGINE else self.base),
            startup_timeout_seconds=30,
            shutdown_timeout_seconds=1,
        )

    def _engine(self, handler: FilesystemTaskHandler | None = None) -> OperationEngine:
        engine = OperationEngine(
            self.application.context,
            self.application.store,
            self.registry,
            supervisor=self.supervisor,
            service_spec_factory=lambda _component, _resolved: self._program(ENGINE),
            task_handler=handler,
            lifecycle_lock=self.application.lifecycle_lock,
        )
        self.addCleanup(engine.shutdown)
        if isinstance(handler, Handler):
            self.addCleanup(handler.go_on.set)
        return engine

    def _submit(
        self,
        kind: OperationKind,
        desired: DesiredComponentState | None = None,
        *,
        component: str = "xtts",
    ) -> str:
        plan = self.application.plan(
            kind=kind, desired={component: desired or DesiredComponentState()}
        )
        operation, _created = self.application.submit_operation(
            plan_id=plan.id,
            plan_digest=plan.digest,
            accepted_confirmations=tuple(item.key for item in plan.confirmations),
            idempotency_key=str(uuid.uuid4()),
        )
        return operation.id

    def _operation(self, operation_id: str):
        return self.application.store.get_operation(operation_id)

    def _task(self, operation_id: str, kind: str):
        return next(
            record
            for record in self.application.store.operation_tasks(operation_id)
            if record.task.kind == kind
        )

    def _process(self, service: str):
        runtime = self.supervisor._runtime.get(service)
        process = runtime.process if runtime is not None else None
        return process if process is not None and process.poll() is None else None

    def _narrate(self, keys=NARRATION, kind: str = "generation.run") -> str:
        return self.jobs.enqueue(kind, {}, resource_keys=list(keys)).id

    def _set(self, job_id: str, status: str) -> None:
        with self.database.session() as session:
            job = session.get(Job, job_id)
            assert job is not None
            job.status = status

    def _until(self, condition, message: str):
        deadline = time.monotonic() + PATIENCE
        while True:
            # SQLite can refuse a reader while another connection closes the file.
            with contextlib.suppress(sqlite3.OperationalError):
                if found := condition():
                    return found
            self.assertLess(time.monotonic(), deadline, message)
            time.sleep(0.05)

    def _ended(self, operation_id: str) -> OperationState:
        self._until(
            lambda: self._operation(operation_id).state not in ACTIVE, "the operation goes on"
        )
        return self._operation(operation_id).state

    def _version(self) -> str:
        active = active_component_path(self.application.context.layout, "xtts")
        assert active is not None
        return (active / "marker.txt").read_text(encoding="utf-8")

    def _waiting(self, operation_id: str) -> str:
        return self._until(
            lambda: (
                detail
                if str(detail := self._operation(operation_id).detail).startswith("Waiting until")
                else ""
            ),
            "the operation does not wait",
        )

    def _runtime(self, action: str):
        api = create_api(
            self.application,
            self.supervisor,
            client_secret="fixture-secret",
            shutdown_callback=lambda: None,
        )
        return api.test_client().post(
            f"/v1/runtime/{action}",
            headers={
                "Authorization": "Bearer fixture-secret",
                "Host": "127.0.0.1",
                "Idempotency-Key": str(uuid.uuid4()),
            },
            json={"service_ids": [ENGINE]},
        )

    def test_a_narration_goes_on_during_a_download_and_the_engine_changes_after_it(self) -> None:
        download = Handler("stage_component")
        operation = self._submit(OperationKind.UPDATE)
        engine = self._engine(download)
        engine.start()
        engine.enqueue(operation)
        self.assertTrue(download.reached.wait(PATIENCE))

        self.assertIs(self._process(ENGINE), self.first_process)
        self.assertEqual(200, self._runtime("restart").status_code)
        running = self._process(ENGINE)
        self.assertIsNotNone(running)
        narration = self._narrate()
        cloud = self._narrate(CLOUD_NARRATION)
        self._set(narration, "running")
        download.go_on.set()
        self.assertEqual(
            self._waiting(operation),
            "Waiting until the running work has finished: 1 narration",
        )
        self.assertIs(self._process(ENGINE), running)
        self.assertEqual("one", self._version())
        # A person can go on working: nothing has been closed yet.
        self._set(self._narrate(), "succeeded")

        self._set(narration, "succeeded")
        self.assertEqual(self._ended(operation), OperationState.SUCCEEDED)
        self.assertEqual("two", self._version())
        self.assertIsNotNone(self._process(ENGINE))
        self.assertIsNot(self._process(ENGINE), running)
        # It spoke with a provider on the internet, which nobody changed.
        with self.database.session() as session:
            job = session.get(Job, cloud)
            assert job is not None
            self.assertEqual("queued", job.status)

    def test_pandrator_runs_again_once_its_undoing_was_finished(self) -> None:
        layout = self.application.context.layout
        services = (PANDRATOR_API_SERVICE, PANDRATOR_WORKER_SERVICE)

        def programs(*_arguments) -> tuple[ManagedProcessSpec, ...]:
            active = active_component_path(layout, "pandrator")
            return tuple(
                self._program(service).model_copy(update={"cwd": str(active)})
                for service in services
            )

        specs = mock.patch.object(
            FilesystemTaskHandler, "_application_runtime_specs", side_effect=programs
        )
        specified = specs.start()
        self.addCleanup(specs.stop)
        install = self._submit(OperationKind.INSTALL, component="pandrator")
        self._engine()._execute(install)
        self.assertEqual(self._operation(install).state, OperationState.SUCCEEDED)
        first = active_component_path(layout, "pandrator")
        self._release("three")

        # The update fails behind the exchange, and a file is in use when it is undone.
        handler = FilesystemTaskHandler()
        engine = self._engine(handler)
        self.application.attach_operation_queue(engine)
        update = self._submit(OperationKind.UPDATE, component="pandrator")
        before = [self._process(service) for service in services]
        with (
            mock.patch.object(handler, "_execute_start_application", side_effect=OSError("full")),
            mock.patch.object(
                handler, "_rollback_activate_component", side_effect=PermissionError(13, "in use")
            ),
        ):
            engine.start()
            engine.enqueue(update)
            self.assertEqual(self._ended(update), OperationState.RECOVERY_REQUIRED)
        self.assertEqual(before, [self._process(service) for service in services])

        with mock.patch.object(engine_module, "ApplicationWork") as work:
            # The first attempt ends the worker and not the other, which goes on.
            stop = self.supervisor.stop

            def stop_one(service_id):
                if service_id == PANDRATOR_API_SERVICE:
                    raise OSError("not ours")
                return stop(service_id)

            with (
                mock.patch.object(self.supervisor, "stop", side_effect=stop_one),
                self.assertRaisesRegex(OSError, "not ours"),
            ):
                engine._stop_before_undoing(self._operation(update))
            work.return_value.go_on.assert_called_once_with()
            self.assertIsNone(self._process(PANDRATOR_WORKER_SERVICE))
            self.application.finish_undo(update)
            self.assertEqual(self._ended(update), OperationState.FAILED)
        self.assertIs(True, work.return_value.pause.call_args.kwargs["goes_on"])
        self.assertEqual(first, active_component_path(layout, "pandrator"))
        for service, process in zip(services, before, strict=True):
            self.assertIsNotNone(self._process(service))
            self.assertIsNot(self._process(service), process)
            spec = self.supervisor.spec(service)
            assert spec is not None
            self.assertEqual(str(first), spec.cwd)
        self.assertNotIn("starts_again", self._operation(update).recovery)

        # It starts with what was chosen for transcription, and says when it does not start.
        execution = mock.Mock(supervisor=self.supervisor, context=self.application.context)
        chosen = DesiredComponentState(quantization="q5", options={"engine": "parakeet"})
        execution.store.component_records.return_value = {"crispasr": (chosen, None)}
        for service in services:
            self.supervisor.stop(service)
        handler.start_application_again(execution, services)
        self.assertEqual(
            {"CRISPASR_DEFAULT_ENGINE": "parakeet", "CRISPASR_DEFAULT_QUANTIZATION": "q5"},
            specified.call_args.args[1],
        )
        undone = self._operation(update)
        for failure in ({"explanation": "The disk is full.", "retry": True}, None):
            undone.recovery = {"starts_again": list(services)}
            if failure is not None:
                undone.recovery["failure"] = failure
            execution = mock.Mock(supervisor=self.supervisor)
            with (
                self.subTest(failure=failure),
                mock.patch.object(handler, "start_application_again", side_effect=OSError("no")),
                mock.patch.object(engine.store, "operation_tasks", return_value=[]),
                mock.patch.object(handler, "finalize"),
            ):
                engine._rollback(execution, undone, RuntimeError("it broke"), cancelled=False)
                ended = self._operation(update)
                told = ended.recovery.get("failure", {}).get("explanation", ended.error_message)
                self.assertRegex(told, "^(The disk is full|it broke).* did not start again by")

    def test_nothing_starts_while_the_journal_cannot_be_read(self) -> None:
        store = self.application.store
        self.assertTrue(daemon._programs_may_start(store))
        full = sqlite3.OperationalError("database or disk is full")
        with mock.patch.object(daemon, "operation_that_changes", side_effect=full):
            self.assertFalse(daemon._programs_may_start(store))

    def test_a_run_that_starts_just_before_the_stop_delays_it(self) -> None:
        operation = self._submit(OperationKind.UPDATE)
        look = engine_module.work_in_the_way
        started: list[str] = []

        def look_and_lose_the_race(*arguments, final: bool):
            found = look(*arguments, final=final)
            if not final and not found and not started:
                started.append(self._narrate())
            return found

        with mock.patch.object(
            engine_module, "work_in_the_way", side_effect=look_and_lose_the_race
        ):
            engine = self._engine()
            engine.start()
            engine.enqueue(operation)
            self._waiting(operation)
            self.assertIs(self._process(ENGINE), self.first_process)
            stop = self._task(operation, "stop_service")
            self.assertEqual((stop.state, stop.attempt), (TaskState.PENDING, 0))
            # Work and programs are as free again as they were before.
            self._set(self._narrate(), "succeeded")
            self.assertTrue(self.application.lifecycle_lock.acquire(timeout=30))
            self.application.lifecycle_lock.release()
            self._set(started[0], "succeeded")
            self.assertEqual(self._ended(operation), OperationState.SUCCEEDED)
        self.assertEqual("two", self._version())

    def test_while_an_engine_changes_only_what_needs_it_has_to_wait(self) -> None:
        change = Handler("activate_component")
        operation = self._submit(OperationKind.UPDATE)
        engine = self._engine(change)
        engine.start()
        engine.enqueue(operation)
        self.assertTrue(change.reached.wait(PATIENCE))

        with self.assertRaisesRegex(ValueError, "The Manager is changing XTTS at the moment"):
            self._narrate()
        self._narrate(CLOUD_NARRATION)
        self._narrate(["session:three"], "export.create")
        self.assertEqual(409, self._runtime("start").status_code)
        change.go_on.set()
        self.assertEqual(self._ended(operation), OperationState.SUCCEEDED)
        self._narrate()

    def test_removing_pandrator_puts_its_work_aside_and_does_not_wait_for_it(self) -> None:
        # An export says of no service that it needs it, so an engine would wait for it.
        self._set(self._narrate(["session:one"], "output.export"), "running")
        engine = self._engine()
        operation = mock.Mock(id="removal", detail=None)
        execution = mock.Mock(operation=operation)
        record = mock.Mock(attempt=0)
        record.task.id, record.task.kind = "pandrator:stop", "stop_service"
        record.task.component_id = "pandrator"
        lifecycle = engine_module._Lifecycle(self.application.lifecycle_lock)
        self.addCleanup(lifecycle.release)

        with mock.patch.object(engine, "_pause", side_effect=AssertionError("it waits")):
            engine._begin_changes(execution, record, lifecycle)

        self.assertTrue(lifecycle.held)

    def test_a_power_cut_in_a_download_leaves_nothing_to_wait_for(self) -> None:
        narration = self._narrate()
        operation = self._submit(OperationKind.UPDATE)
        # As for audio.cpp, which used to refuse beside a job in the database.
        with mock.patch.object(engine_module, "plan_touches_audio_cpp", return_value=True):
            installed = mock.patch.object(
                engine_module, "installed_pandrator", return_value="0.23.4"
            )
            with installed, self.assertRaises(PowerCut):
                self._set(narration, "succeeded")
                narration = self._narrate()
                self._engine(Handler("stage_component", cut="before"))._execute(operation)
            self._set(narration, "running")
            self._lose_power()
            engine = self._engine()
            engine.start()
            self.assertEqual(self._ended(operation), OperationState.SUCCEEDED)
        self.assertEqual("two", self._version())
        self.assertIsNotNone(self._process(ENGINE))

    def test_a_job_that_nobody_works_on_is_not_waited_for(self) -> None:
        # Only a worker ends a job, and none starts while an engine is being changed.
        self._narrate()
        self.supervisor.stop(PANDRATOR_WORKER_SERVICE)
        self.assertIsNotNone(self._process(PANDRATOR_API_SERVICE))
        operation = self._submit(OperationKind.UPDATE)
        engine = self._engine()
        # One that has crashed comes back by itself and takes the job up.
        again = mock.Mock(due_monotonic=time.monotonic() + 3600)
        self.supervisor._pending[PANDRATOR_WORKER_SERVICE] = again
        engine.start()
        engine.enqueue(operation)
        self._waiting(operation)
        self.supervisor._pending.clear()
        self.assertEqual(self._ended(operation), OperationState.SUCCEEDED)
        self.assertEqual("two", self._version())

    def test_cancelling_the_wait_leaves_the_engine_as_it_was(self) -> None:
        narration = self._narrate()
        operation = self._submit(OperationKind.UPDATE)
        engine = self._engine()
        engine.start()
        engine.enqueue(operation)
        self._waiting(operation)
        self.application.store.request_cancellation(operation)
        self.assertEqual(self._ended(operation), OperationState.CANCELLED)
        self.assertIs(self._process(ENGINE), self.first_process)
        self.assertEqual("one", self._version())
        self.assertEqual(self._task(operation, "stop_service").attempt, 0)
        self._set(narration, "succeeded")

    def test_the_manager_can_close_during_the_wait_and_goes_on_with_it_later(self) -> None:
        narration = self._narrate()
        operation = self._submit(OperationKind.UPDATE)
        engine = self._engine()
        engine.start()
        engine.enqueue(operation)
        self._waiting(operation)
        self.assertTrue(engine.shutdown(timeout=30))
        self.assertIn(self._operation(operation).state, ACTIVE)
        self.assertIs(self._process(ENGINE), self.first_process)

        again = self._engine()
        again.start()
        self._waiting(operation)
        self._set(narration, "succeeded")
        self.assertEqual(self._ended(operation), OperationState.SUCCEEDED)
        self.assertEqual("two", self._version())

    def test_a_cut_before_anything_was_stopped_opens_the_way_again(self) -> None:
        operation = self._submit(OperationKind.UPDATE)
        with self.assertRaises(PowerCut):
            self._engine(Handler("stop_service", cut="before"))._execute(operation)
        self.assertEqual(self._task(operation, "stop_service").state, TaskState.RUNNING)
        with self.assertRaises(ValueError):
            self._narrate()

        engine = self._engine()
        engine._recover_interrupted()
        self.assertEqual(self._task(operation, "stop_service").attempt, 0)
        self._narrate()
        engine.start()
        self._waiting(operation)
        self.assertIs(self._process(ENGINE), self.first_process)

    def test_programs_come_back_only_after_an_interrupted_change(self) -> None:
        operation = self._submit(OperationKind.UPDATE)
        with self.assertRaises(PowerCut):
            self._engine(Handler("stop_service", cut="after"))._execute(operation)
        self._lose_power()
        change = Handler("activate_component")
        engine = self._engine(change)
        failures: list[dict] = []
        from pandrator_manager.model_maintenance import operation_that_changes

        store = self.application.store
        refused = threading.Event()

        def may_start() -> bool:
            if operation_that_changes(store) is None:
                return True
            refused.set()
            return False

        restoring = threading.Thread(
            target=lambda: failures.append(
                self.supervisor.restore_desired(
                    lifecycle_lock=self.application.lifecycle_lock, may_start=may_start
                )
            )
        )
        restoring.start()
        self.addCleanup(restoring.join, 60)
        self.assertTrue(refused.wait(PATIENCE))
        self.assertIsNone(self._process(PANDRATOR_API_SERVICE))
        engine.start()
        self.assertTrue(change.reached.wait(PATIENCE))
        self.assertIsNone(self._process(PANDRATOR_API_SERVICE))
        change.go_on.set()
        self.assertEqual(self._ended(operation), OperationState.SUCCEEDED)
        restoring.join(60)
        self.assertEqual([{}], failures)
        self.assertIsNotNone(self._process(PANDRATOR_API_SERVICE))
        self.assertIsNotNone(self._process(ENGINE))
        self.assertEqual("two", self._version())


class PreparedVersionTests(unittest.TestCase):
    """The environment of a new Pandrator is made while the present one works."""

    # Not by a name of this module, where pytest would collect its tests once more.
    _application = application_recovery.ApplicationRecoveryTests
    _cleanup = _application._cleanup
    _capture = _application._capture
    _commit = _application._commit
    _supervisor = _application._supervisor
    _specs = _application._specs
    _engine = _application._engine
    _submit = _application._submit
    _start_record = staticmethod(_application._start_record)
    _install = _application._install
    _reopen = _application._reopen

    def setUp(self) -> None:
        application_recovery.ApplicationRecoveryTests.setUp(self)
        (self.repository / "pixi.toml").write_text("[workspace]\n", encoding="utf-8")
        porcelain.add(str(self.repository), paths=["pixi.toml"])
        self._commit("one")
        # Stands in for Pixi: it makes an environment in the folder it is given.
        self.pixi = self.base / "pixi.py"
        self.pixi.write_text(
            "import sys, time\n"
            "from pathlib import Path\n"
            "slot = Path(sys.argv[1])\n"
            "(slot / 'environment').write_text('half')\n"
            "while (slot.parents[3] / 'slow').exists(): time.sleep(0.05)\n"
            "(slot / 'environment').write_text('whole')\n",
            encoding="utf-8",
        )
        command = mock.patch.object(
            activation_tasks,
            "pixi_python",
            side_effect=lambda _layout, slot: (sys.executable, str(self.pixi), str(slot)),
        )
        command.start()
        self.addCleanup(command.stop)

    def _slow(self) -> Path:
        return self.application.context.layout.root.parent / "slow"

    def _environments(self) -> dict[Path, str]:
        versions = self.application.context.layout.app_versions
        return {
            path.parent: path.read_text(encoding="utf-8") for path in versions.glob("*/environment")
        }

    def _update(self) -> str:
        self._install()
        self._commit("two")
        return self._submit(OperationKind.UPDATE).id

    def test_the_environment_is_whole_before_the_old_version_stops(self) -> None:
        operation = self._update()
        seen: list[dict[Path, str]] = []
        stop = self.supervisor.stop

        def look_and_stop(service_id):
            seen.append(self._environments())
            return stop(service_id)

        with mock.patch.object(self.supervisor, "stop", side_effect=look_and_stop):
            self._engine(self.application, self.supervisor)._execute(operation)
        self.assertEqual(
            self.application.store.get_operation(operation).state, OperationState.SUCCEEDED
        )
        active = active_component_path(self.application.context.layout, "pandrator")
        self.assertNotEqual(active, self.original_slot)
        self.assertEqual({active: "whole"}, seen[0])

    def _start_slowly(self, operation: str) -> tuple[OperationEngine, Path]:
        self._slow().touch()
        self.addCleanup(self._slow().unlink, missing_ok=True)
        engine = self._engine(self.application, self.supervisor)
        engine.start()
        engine.enqueue(operation)
        deadline = time.monotonic() + PATIENCE
        while "half" not in self._environments().values():
            self.assertLess(time.monotonic(), deadline, "no environment is being made")
            time.sleep(0.02)
        self.assertEqual(
            active_component_path(self.application.context.layout, "pandrator"),
            self.original_slot,
        )
        self.assertTrue(all(process.poll() is None for process in self.original_processes))
        return engine, next(iter(self._environments()))

    def test_cancelling_it_takes_away_the_new_version_only(self) -> None:
        operation = self._update()
        _engine, slot = self._start_slowly(operation)
        self.application.store.request_cancellation(operation)
        deadline = time.monotonic() + PATIENCE
        while self.application.store.get_operation(operation).state in ACTIVE:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        self.assertEqual(
            self.application.store.get_operation(operation).state, OperationState.CANCELLED
        )
        self.assertFalse(slot.exists())
        self.assertEqual(
            active_component_path(self.application.context.layout, "pandrator"),
            self.original_slot,
        )
        self.assertTrue(all(process.poll() is None for process in self.original_processes))

    def test_a_power_cut_in_it_goes_on_in_the_same_folder(self) -> None:
        operation = self._update()

        class Cut(FilesystemTaskHandler):
            def _execute_verify_component(self, execution, task):
                super()._execute_verify_component(execution, task)
                raise PowerCut()

        with self.assertRaises(PowerCut):
            self._engine(self.application, self.supervisor, handler_class=Cut)._execute(operation)
        environments = self._environments()
        self.assertEqual(["whole"], list(environments.values()))
        slot = next(iter(environments))
        (slot / "environment").write_text("half", encoding="utf-8")
        application, supervisor = self._reopen()
        self.assertEqual(
            active_component_path(application.context.layout, "pandrator"), self.original_slot
        )
        engine = self._engine(application, supervisor)
        engine._recover_interrupted()
        engine._execute(operation)
        self.assertEqual(application.store.get_operation(operation).state, OperationState.SUCCEEDED)
        self.assertEqual(active_component_path(application.context.layout, "pandrator"), slot)
        self.assertEqual("whole", (slot / "environment").read_text(encoding="utf-8"))
        self._capture(supervisor)


class PlanTests(unittest.TestCase):
    """In which order the tasks of several components stand."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        definitions = [
            ComponentDefinition(
                id=component,
                label=component,
                driver="marker",
                repo_url="https://example.invalid/fixture.git",
                source_markers=("marker.txt",),
                owned_paths=(component,),
                resource_locks=(f"component:{component}",),
                service_key=service,
            )
            for component, service in (("pandrator", None), ("xtts", ENGINE))
        ]
        registry = ComponentRegistry(tuple(definitions), (MarkerComponentDriver(),))
        self.application = create_application(Path(temporary.name) / "workspace", registry=registry)

    def _install(self, component: str) -> None:
        layout = self.application.context.layout
        pointer = component_pointer(layout, component)
        slot = pointer.parent / "versions" / "one"
        slot.mkdir(parents=True)
        (slot / "marker.txt").write_text("one", encoding="utf-8")
        pointer.write_text(json.dumps({"version": "one", "path": str(slot)}), encoding="utf-8")

    def _order(self, kind: OperationKind) -> list[str]:
        newest = ReleaseTag(name="v.0.2.0", version="0.2.0", object_id="2" * 40)
        with mock.patch("pandrator_manager.components.builtin.newest_release", return_value=newest):
            plan = self.application.plan(
                kind=kind,
                desired={
                    "pandrator": DesiredComponentState(options={"start_after_install": True}),
                    "xtts": DesiredComponentState(),
                },
            )
        done: set[str] = set()
        for task in plan.tasks:
            self.assertLessEqual(set(task.dependencies), done, task.id)
            done.add(task.id)
        return [task.id for task in plan.tasks if task.component_id in {"pandrator", "xtts"}]

    def test_an_update_downloads_everything_before_anything_stops(self) -> None:
        self._install("pandrator")
        self._install("xtts")
        self.assertEqual(
            [
                "pandrator:stage",
                "pandrator:verify",
                "xtts:stage",
                "xtts:verify",
                "xtts:stop",
                "pandrator:activate",
                "xtts:activate",
                "xtts:validate-service",
                "pandrator:start",
            ],
            self._order(OperationKind.UPDATE)[:9],
        )

    def test_a_first_installation_makes_pandrator_ready_for_the_engines(self) -> None:
        self.assertEqual(
            [
                "pandrator:stage",
                "pandrator:verify",
                "pandrator:activate",
                "xtts:stage",
                "xtts:verify",
                "xtts:activate",
                "xtts:validate-service",
                "pandrator:start",
            ],
            self._order(OperationKind.INSTALL)[:8],
        )


if __name__ == "__main__":
    unittest.main()
