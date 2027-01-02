"""Native service lifecycle intent and receipt-loss recovery."""

from __future__ import annotations

import contextlib
import json
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from dulwich import porcelain

from pandrator_manager import application as application_module
from pandrator_manager import daemon
from pandrator_manager.api import create_api
from pandrator_manager.application import create_application
from pandrator_manager.components import ComponentRegistry
from pandrator_manager.components.builtin import MarkerComponentDriver
from pandrator_manager.components.slots import active_component_path
from pandrator_manager.context import CancellationToken
from pandrator_manager.failures import ServiceFailure
from pandrator_manager.models import (
    TERMINAL_OPERATION_STATES,
    ComponentDefinition,
    ComputeVariant,
    DesiredComponentState,
    HealthProbeSpec,
    HealthResult,
    HealthState,
    ManagedProcessSpec,
    ManagedService,
    OperationKind,
    OperationState,
    ProcessIdentity,
    TaskState,
)
from pandrator_manager.operations import OperationEngine, activation_tasks, service_tasks
from pandrator_manager.operations import engine as engine_module
from pandrator_manager.operations.contracts import OperationTaskContext
from pandrator_manager.operations.handlers import FilesystemTaskHandler
from pandrator_manager.supervisor import ProcessSupervisor
from pandrator_manager.supervisor import runtime as supervisor_runtime
from tests.manager_sentence_model import have_sentence_model


class _StopInterrupted(BaseException):
    pass


class _InterruptedHandler(FilesystemTaskHandler):
    def _execute_stop_service(self, execution, task):
        super()._execute_stop_service(execution, task)
        raise _StopInterrupted()


class _ValidationInterruptedHandler(FilesystemTaskHandler):
    def _execute_validate_service(self, execution, task):
        super()._execute_validate_service(execution, task)
        raise _StopInterrupted()


class _ValidationFailedHandler(FilesystemTaskHandler):
    def _execute_validate_service(self, execution, task):
        super()._execute_validate_service(execution, task)
        raise RuntimeError("injected failure before validation receipt return")


class ServiceRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.repository = self.base / "origin"
        porcelain.init(str(self.repository))
        self._commit("one")
        self.registry = ComponentRegistry(
            (
                ComponentDefinition(
                    id="fixture",
                    label="Fixture service",
                    driver="marker",
                    repo_url=str(self.repository),
                    source_markers=("marker.txt",),
                    owned_paths=("services/fixture",),
                    resource_locks=("component:fixture",),
                    service_key="fixture.service",
                    compute_variants=(ComputeVariant.CPU, ComputeVariant.CUDA),
                ),
            ),
            (MarkerComponentDriver(),),
        )
        self.application = create_application(self.base / "workspace", registry=self.registry)
        have_sentence_model(self.application.context.layout)
        self.supervisor = self._supervisor(self.application)

    def _commit(self, contents: str) -> None:
        (self.repository / "marker.txt").write_text(contents, encoding="utf-8")
        porcelain.add(str(self.repository), paths=["marker.txt"])
        porcelain.commit(
            str(self.repository),
            message=contents.encode(),
            author=b"Fixture <fixture@example.invalid>",
            committer=b"Fixture <fixture@example.invalid>",
        )
        # Each commit is a release, as Pandrator's own repository tags them.
        porcelain.tag_create(
            str(self.repository),
            f"v.0.1.{len(porcelain.tag_list(str(self.repository)))}".encode(),
        )

    def _supervisor(self, application):
        supervisor = ProcessSupervisor(
            application.context,
            application.store,
            manager_instance_id=str(uuid.uuid4()),
        )
        self.addCleanup(self._stop_children, supervisor)
        return supervisor

    @staticmethod
    def _stop_children(supervisor) -> None:
        # Keep handles even if native shutdown removes the runtime entries.
        runtimes = list(supervisor._runtime.values())
        try:
            supervisor.shutdown(stop_children=True)
        finally:
            for runtime in runtimes:
                process = runtime.process
                if process is not None:
                    if process.poll() is None:
                        process.kill()
                    process.wait(timeout=5)
                if runtime.log_handle is not None:
                    runtime.log_handle.close()
                    runtime.log_handle = None

    def _spec(self, application, component_id="fixture"):
        active = active_component_path(application.context.layout, component_id)
        self.assertIsNotNone(active)
        return ManagedProcessSpec(
            service_id="fixture.service",
            component_id=component_id,
            label="Fixture service",
            executable=sys.executable,
            arguments=("-c", "import time; time.sleep(600)"),
            cwd=str(active),
            startup_timeout_seconds=30,
            shutdown_timeout_seconds=1,
        )

    def _engine(self, application, supervisor, *, handler=None, fault=None):
        engine = OperationEngine(
            application.context,
            application.store,
            application.registry,
            supervisor=supervisor,
            service_spec_factory=lambda component_id, _resolved: self._spec(
                application, component_id
            ),
            task_handler=handler,
            fault_injector=fault,
            lifecycle_lock=application.lifecycle_lock,
        )
        self.addCleanup(engine.shutdown)
        return engine

    def _submit(self, kind, desired=None):
        plan = self.application.plan(
            kind=kind,
            desired={"fixture": desired if desired is not None else DesiredComponentState()},
        )
        operation, created = self.application.submit_operation(
            plan_id=plan.id,
            plan_digest=plan.digest,
            accepted_confirmations=tuple(item.key for item in plan.confirmations),
            idempotency_key=str(uuid.uuid4()),
        )
        self.assertTrue(created)
        return operation

    def _install(self) -> None:
        installed = self._submit(
            OperationKind.INSTALL,
            DesiredComponentState(options={"start_after_install": True}),
        )
        self._engine(self.application, self.supervisor)._execute(installed.id)
        self.assertEqual(
            self.application.store.get_operation(installed.id).state,
            OperationState.SUCCEEDED,
        )
        self.original_spec = self.supervisor.spec("fixture.service")
        self.original_slot = active_component_path(self.application.context.layout, "fixture")
        self.original_process = self.supervisor._runtime["fixture.service"].process
        self.assertIsNotNone(self.original_process)
        assert self.original_process is not None
        self.assertIsNone(self.original_process.poll())
        self.assertTrue(self.supervisor.snapshot()[0].desired_running)
        self.assertEqual(self.application.store.configuration_revision(), 1)

    def _interrupt(self):
        self._install()
        self._commit("two")
        operation = self._submit(OperationKind.UPDATE)
        interrupted = self._engine(self.application, self.supervisor, handler=_InterruptedHandler())
        with self.assertRaises(_StopInterrupted):
            interrupted._execute(operation.id)
        stop = self._stop_record(self.application, operation.id)
        self.assertEqual(stop.state, TaskState.RUNNING)
        self.assertEqual(stop.attempt, 1)
        self.assertEqual(stop.result, {})
        assert self.original_process is not None
        self.assertIsNotNone(self.original_process.poll())
        self.assertFalse(self.supervisor.snapshot()[0].desired_running)
        self.assertIsNone(self.supervisor.snapshot()[0].process)
        return operation

    @staticmethod
    def _stop_record(application, operation_id):
        return next(
            record
            for record in application.store.operation_tasks(operation_id)
            if record.task.kind == "stop_service"
        )

    def _reopen(self):
        self.supervisor.shutdown(stop_children=False)
        application = create_application(self.base / "workspace", registry=self.registry)
        supervisor = self._supervisor(application)
        assert self.original_spec is not None
        supervisor.register(self.original_spec)
        return application, supervisor

    def _journal(self, operation):
        directory = self.application.context.layout.staging / operation.id / "service-stops"
        journals = list(directory.glob("*.json"))
        self.assertEqual(len(journals), 1)
        return journals[0]

    def _assert_running(self, supervisor) -> None:
        service = supervisor.snapshot()[0]
        self.assertTrue(service.desired_running)
        self.assertIsNotNone(service.process)
        process = supervisor._runtime["fixture.service"].process
        self.assertIsNotNone(process)
        assert process is not None
        self.assertIsNone(process.poll())

    def _resume(self, *, rollback: bool) -> None:
        operation = self._interrupt()
        application, supervisor = self._reopen()

        def fail_after_activation(_operation, task, _result):
            if task.kind == "activate_component":
                raise RuntimeError("injected activation failure after interrupted stop")

        engine = self._engine(
            application, supervisor, fault=fail_after_activation if rollback else None
        )
        engine._recover_interrupted()
        engine._execute(operation.id)
        self.assertEqual(
            application.store.get_operation(operation.id).state,
            OperationState.FAILED if rollback else OperationState.SUCCEEDED,
        )
        stopped = self._stop_record(application, operation.id)
        self.assertEqual(stopped.attempt, 2)
        self.assertTrue(stopped.result["was_running"])
        self.assertTrue(stopped.result["desired_running"])
        self._assert_running(supervisor)
        active = active_component_path(application.context.layout, "fixture")
        self.assertIsNotNone(active)
        assert active is not None
        self.assertEqual((active / "marker.txt").read_text(), "one" if rollback else "two")
        self.assertEqual(application.store.configuration_revision(), 1 if rollback else 2)
        if rollback:
            self.assertEqual(active, self.original_slot)
            self.assertEqual(supervisor.spec("fixture.service"), self.original_spec)
        self.assertFalse((application.context.layout.staging / operation.id).exists())

    def test_a_port_taken_by_another_program_shows_stopped_with_the_reason(self) -> None:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            self.application.store.save_service(
                ManagedService(
                    id="fixture.service",
                    component_id="fixture",
                    service_key="fixture.service",
                    desired_running=True,
                    port=port,
                    health=HealthResult(
                        state=HealthState.HEALTHY,
                        service_id="fixture.service",
                    ),
                    process=ProcessIdentity(
                        pid=4194000,
                        create_time=1.0,
                        executable=sys.executable,
                        manager_instance_id="old",
                    ),
                )
            )
            spec = ManagedProcessSpec(
                service_id="fixture.service",
                component_id="fixture",
                label="Fixture service",
                executable=sys.executable,
                arguments=("-c", "import time; time.sleep(600)"),
                cwd=str(self.base),
                ports=(port,),
                startup_timeout_seconds=30,
            )
            self.supervisor.register(spec)
            failures = self.supervisor.restore_desired()
            self.assertIn("fixture.service", failures)
            self.assertIn("is in use", failures["fixture.service"])
            (service,) = self.supervisor.snapshot()
            self.assertIsNone(service.process)
            self.assertEqual(HealthState.STOPPED, service.health.state)
            self.assertIn("port", service.health.message)
            self.assertIn("port", service.failure or "")

    def test_restoring_a_slow_engine_can_be_stopped_while_it_starts(self) -> None:
        spec = ManagedProcessSpec(
            service_id="engine.service",
            component_id="fixture",
            label="Slow engine",
            executable=sys.executable,
            arguments=("-c", "import time; time.sleep(600)"),
            cwd=str(self.base),
            readiness=HealthProbeSpec(kind="tcp", host="127.0.0.1", port=9, timeout_seconds=0.2),
            startup_timeout_seconds=30,
            shutdown_timeout_seconds=1,
        )
        self.supervisor.register(spec)
        self.application.store.save_service(
            ManagedService(
                id="engine.service",
                component_id="fixture",
                service_key="engine.service",
                desired_running=True,
                health=HealthResult(
                    state=HealthState.STOPPED,
                    service_id="engine.service",
                ),
            )
        )
        errors: list[BaseException] = []

        def restore() -> None:
            try:
                self.supervisor.restore_desired(lifecycle_lock=self.application.lifecycle_lock)
            except BaseException as error:
                errors.append(error)

        restorer = threading.Thread(target=restore, daemon=True)
        self.addCleanup(restorer.join, 10)
        self.addCleanup(self.supervisor.shutdown, stop_children=True)
        restorer.start()
        deadline = time.monotonic() + 60
        while not any(
            service.id == "engine.service" and service.process is not None
            for service in self.application.store.list_services()
        ):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        started = time.monotonic()
        stopped = self.supervisor.stop("engine.service")

        self.assertLess(time.monotonic() - started, 2.0)
        restorer.join(30)
        self.assertFalse(restorer.is_alive())
        self.assertEqual([], errors)
        self.assertIsNone(stopped.process)
        self.assertFalse(stopped.desired_running)
        self.assertEqual(HealthState.STOPPED, stopped.health.state)

    def _restore_service(
        self,
        service_id: str,
        *,
        readiness: HealthProbeSpec | None = None,
    ) -> ManagedProcessSpec:
        spec = ManagedProcessSpec(
            service_id=service_id,
            component_id="fixture",
            label=service_id,
            executable=sys.executable,
            arguments=("-c", "import time; time.sleep(600)"),
            cwd=str(self.base),
            readiness=readiness or HealthProbeSpec(kind="none"),
            startup_timeout_seconds=30,
            shutdown_timeout_seconds=1,
        )
        self.supervisor.register(spec)
        self.application.store.save_service(
            ManagedService(
                id=service_id,
                component_id="fixture",
                service_key=service_id,
                desired_running=True,
                health=HealthResult(
                    state=HealthState.STOPPED,
                    service_id=service_id,
                ),
            )
        )
        return spec

    def _wait_for_process(self, service_id: str) -> None:
        deadline = time.monotonic() + 60
        while not any(
            item.id == service_id and item.process is not None
            for item in self.application.store.list_services()
        ):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)

    def test_restoring_does_not_start_a_service_stopped_while_it_waits(self) -> None:
        self._restore_service("first.service")
        self._restore_service("second.service")
        stop_started = threading.Event()
        stop_done = threading.Event()
        stopped: list[ManagedService] = []
        errors: list[BaseException] = []
        results: list[dict[str, str]] = []

        class _WaitForStopBeforeSecond:
            def __init__(self, lock) -> None:
                self.lock = lock
                self.count = 0

            def __enter__(self):
                self.count += 1
                if self.count == 2 and not stop_done.wait(10):
                    raise AssertionError("Stop on the waiting service did not finish.")
                self.lock.acquire()
                return self

            def __exit__(self, *_args):
                self.lock.release()
                return False

        def restore() -> None:
            try:
                results.append(
                    self.supervisor.restore_desired(
                        lifecycle_lock=_WaitForStopBeforeSecond(self.application.lifecycle_lock)
                    )
                )
            except BaseException as error:
                errors.append(error)

        def stop_second() -> None:
            stop_started.set()
            stopped.append(self.supervisor.stop("second.service"))
            stop_done.set()

        with mock.patch.object(supervisor_runtime, "NO_PROBE_SURVIVAL_SECONDS", 0.2):
            restorer = threading.Thread(target=restore, daemon=True)
            self.addCleanup(restorer.join, 10)
            restorer.start()
            self._wait_for_process("first.service")
            stopper = threading.Thread(target=stop_second, daemon=True)
            self.addCleanup(stopper.join, 10)
            stopper.start()
            self.assertTrue(stop_started.wait(30))
            restorer.join(15)
            stopper.join(30)
        self.assertFalse(restorer.is_alive())
        self.assertFalse(stopper.is_alive())
        self.assertEqual([], errors)
        self.assertEqual([{}], results)
        self.assertEqual("second.service", stopped[0].id)
        self.assertFalse(stopped[0].desired_running)
        self.assertNotIn("second.service", self.supervisor._runtime)
        self.assertFalse(
            (self.application.context.layout.logs / "services" / "second.service.log").exists()
        )

    def test_stopping_the_service_being_restored_goes_on_to_the_next(self) -> None:
        never_ready = HealthProbeSpec(kind="tcp", host="127.0.0.1", port=9, timeout_seconds=0.2)
        self._restore_service("first.service", readiness=never_ready)
        self._restore_service("second.service")
        results: list[dict[str, str]] = []
        errors: list[BaseException] = []

        def restore() -> None:
            try:
                results.append(self.supervisor.restore_desired())
            except BaseException as error:
                errors.append(error)

        restorer = threading.Thread(target=restore, daemon=True)
        self.addCleanup(restorer.join, 10)
        with mock.patch.object(supervisor_runtime, "NO_PROBE_SURVIVAL_SECONDS", 0.2):
            restorer.start()
            self._wait_for_process("first.service")
            stopped_first = self.supervisor.stop("first.service")
            self._wait_for_process("second.service")
            stopped_second = self.supervisor.stop("second.service")
            restorer.join(15)
        self.assertFalse(restorer.is_alive())
        self.assertEqual([], errors)
        self.assertEqual([{}], results)
        self.assertFalse(stopped_first.desired_running)
        self.assertFalse(stopped_second.desired_running)
        self.assertIsNone(stopped_first.process)
        self.assertIsNone(stopped_second.process)

    def test_restoring_passes_over_a_service_removed_before_its_turn(self) -> None:
        self._restore_service("first.service")
        self._restore_service("second.service")

        class _RemoveBeforeSecond:
            def __init__(self, lock, owner) -> None:
                self.lock = lock
                self.owner = owner
                self.count = 0

            def __enter__(self):
                self.lock.acquire()
                self.count += 1
                if self.count == 2:
                    self.owner.supervisor.unregister("second.service")
                return self

            def __exit__(self, *_args):
                self.lock.release()
                return False

        lock = _RemoveBeforeSecond(self.application.lifecycle_lock, self)
        with (
            mock.patch.object(supervisor_runtime, "NO_PROBE_SURVIVAL_SECONDS", 0.2),
            self.assertNoLogs(level="ERROR"),
        ):
            failures = self.supervisor.restore_desired(lifecycle_lock=lock)
        self.assertEqual({}, failures)
        self.assertNotIn("second.service", self.supervisor._specs)
        self.assertNotIn("second.service", self.supervisor._runtime)
        self.assertFalse(
            (self.application.context.layout.logs / "services" / "second.service.log").exists()
        )

    def _api(self):
        secret = "s" * 43
        client = create_api(
            self.application,
            self.supervisor,
            client_secret=secret,
        ).test_client()
        return client, {"Authorization": f"Bearer {secret}"}

    def test_stop_during_an_operations_first_start_is_refused_and_it_finishes(self) -> None:
        installed = self._submit(
            OperationKind.INSTALL,
            DesiredComponentState(options={"start_after_install": True}),
        )
        engine = self._engine(self.application, self.supervisor)
        errors: list[BaseException] = []

        def run() -> None:
            try:
                engine._execute(installed.id)
            except BaseException as error:
                errors.append(error)

        client, auth = self._api()
        with mock.patch.object(supervisor_runtime, "NO_PROBE_SURVIVAL_SECONDS", 0.5):
            worker = threading.Thread(target=run, daemon=True)
            self.addCleanup(worker.join, 60)
            worker.start()
            deadline = time.monotonic() + 60
            while not any(
                service.id == "fixture.service" and service.process is not None
                for service in self.application.store.list_services()
            ):
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            response = client.post(
                "/v1/runtime/stop",
                headers={**auth, "Idempotency-Key": "stop-during-operation-start"},
                json={"service_ids": ["fixture.service"]},
            )
            worker.join(60)
        self.assertEqual(409, response.status_code)
        self.assertEqual(
            "maintenance_in_progress",
            response.get_json()["error"]["code"],
        )
        self.assertEqual([], errors)
        self.assertEqual(
            OperationState.SUCCEEDED,
            self.application.store.get_operation(installed.id).state,
        )
        self.assertTrue(
            any(
                service.id == "fixture.service" and service.process is not None
                for service in self.supervisor.snapshot()
            )
        )

    def test_stop_during_a_network_change_does_not_end_its_start(self) -> None:
        from pandrator_manager.runtime_specs import PANDRATOR_API_SERVICE

        self._restore_service(PANDRATOR_API_SERVICE)
        with mock.patch.object(supervisor_runtime, "NO_PROBE_SURVIVAL_SECONDS", 1.0):
            initial = self.supervisor.start(PANDRATOR_API_SERVICE)
            self.assertIsNotNone(initial.process)
            client, auth = self._api()
            network_client = create_api(
                self.application,
                self.supervisor,
                client_secret=auth["Authorization"].removeprefix("Bearer "),
            ).test_client()
            stop_client, stop_auth = self._api()
            answers: list[tuple[str, int, dict]] = []

            def change_network() -> None:
                response = network_client.put(
                    "/v1/network/application",
                    headers={**auth, "Idempotency-Key": "network-while-starting"},
                    json={
                        "exposure": {
                            "mode": "local",
                            "bind_host": "127.0.0.1",
                            "port": 18199,
                            "public_url": None,
                            "trusted_hosts": [],
                            "proxy_hops": 0,
                            "allow_insecure_remote": False,
                        },
                        "restart_if_running": True,
                    },
                )
                answers.append(
                    ("network", response.status_code, response.get_json(silent=True) or {})
                )

            changer = threading.Thread(target=change_network, daemon=True)
            self.addCleanup(changer.join, 60)
            changer.start()
            old_pid = initial.process.pid
            deadline = time.monotonic() + 60
            while not any(
                service.id == PANDRATOR_API_SERVICE
                and service.process is not None
                and service.process.pid != old_pid
                for service in self.application.store.list_services()
            ):
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            stop_response = stop_client.post(
                "/v1/runtime/stop",
                headers={
                    **stop_auth,
                    "Idempotency-Key": "stop-during-network-change",
                },
                json={"service_ids": [PANDRATOR_API_SERVICE]},
            )
            changer.join(60)
        self.assertEqual(200, stop_response.status_code)
        self.assertEqual(1, len(answers))
        self.assertEqual(200, answers[0][1], answers[0][2])

    def test_stop_during_a_dependency_start_reaches_the_requested_service(self) -> None:
        api_spec = ManagedProcessSpec(
            service_id="pandrator.api",
            component_id="pandrator",
            label="API",
            executable=sys.executable,
            arguments=("-c", "pass"),
            cwd=str(self.base),
            readiness=HealthProbeSpec(kind="tcp", host="127.0.0.1", port=9, timeout_seconds=0.1),
        )
        worker_spec = ManagedProcessSpec(
            service_id="pandrator.worker",
            component_id="pandrator",
            label="Worker",
            executable=sys.executable,
            arguments=("-c", "pass"),
            cwd=str(self.base),
            dependencies=("pandrator.api",),
            readiness=HealthProbeSpec(kind="tcp", host="127.0.0.1", port=9, timeout_seconds=0.1),
        )
        self.supervisor.register(api_spec)
        self.supervisor.register(worker_spec)
        entered = threading.Event()
        release = threading.Event()
        calls: list[str] = []
        outcomes: list[str] = []

        def tracked(spec, *, cancellation=None, **kwargs):
            del kwargs
            calls.append(spec.service_id)
            if spec.service_id == "pandrator.api":
                entered.set()
                self.assertTrue(release.wait(120))
            cancellation.raise_if_requested()
            outcomes.append(spec.service_id)
            return None

        with mock.patch.object(self.supervisor, "_start_one_tracked", side_effect=tracked):

            def start_worker():
                from pandrator_manager.errors import CancellationRequested

                try:
                    self.supervisor.start("pandrator.worker")
                except CancellationRequested:
                    pass

            starter = threading.Thread(target=start_worker, daemon=True)
            starter.start()
            self.addCleanup(release.set)
            self.addCleanup(starter.join, 10)
            self.assertTrue(entered.wait(30))
            self.assertIn("pandrator.worker", self.supervisor.starting_names())
            began = time.monotonic()
            self.supervisor.request_stop(("pandrator.worker",))
            self.assertLess(time.monotonic() - began, 2.0)
            release.set()
            starter.join(30)

        self.assertEqual(calls, ["pandrator.api"])
        self.assertEqual(outcomes, [])
        self.assertEqual(self.supervisor.starting_names(), set())

    def test_stop_reaches_a_start_waiting_for_the_start_lock(self) -> None:
        api_spec = ManagedProcessSpec(
            service_id="pandrator.api",
            component_id="pandrator",
            label="API",
            executable=sys.executable,
            arguments=("-c", "pass"),
            cwd=str(self.base),
            readiness=HealthProbeSpec(kind="tcp", host="127.0.0.1", port=9, timeout_seconds=0.1),
        )
        worker_spec = ManagedProcessSpec(
            service_id="pandrator.worker",
            component_id="pandrator",
            label="Worker",
            executable=sys.executable,
            arguments=("-c", "pass"),
            cwd=str(self.base),
            dependencies=("pandrator.api",),
            readiness=HealthProbeSpec(kind="tcp", host="127.0.0.1", port=9, timeout_seconds=0.1),
        )
        self.supervisor.register(api_spec)
        self.supervisor.register(worker_spec)
        entered = threading.Event()
        release = threading.Event()
        calls: list[str] = []

        def tracked(spec, *, cancellation=None, **kwargs):
            del kwargs
            if spec.service_id == "pandrator.api":
                entered.set()
                self.assertTrue(release.wait(120))
            cancellation.raise_if_requested()
            calls.append(spec.service_id)
            return None

        def start_worker():
            from pandrator_manager.errors import CancellationRequested

            try:
                self.supervisor.start("pandrator.worker")
            except CancellationRequested:
                pass

        def start_api():
            from pandrator_manager.errors import CancellationRequested

            try:
                self.supervisor.start("pandrator.api")
            except CancellationRequested:
                pass

        with mock.patch.object(self.supervisor, "_start_one_tracked", side_effect=tracked):
            api_thread = threading.Thread(target=start_api, daemon=True)
            api_thread.start()
            self.addCleanup(release.set)
            self.addCleanup(api_thread.join, 10)
            self.assertTrue(entered.wait(30))
            worker_thread = threading.Thread(target=start_worker, daemon=True)
            worker_thread.start()
            self.addCleanup(worker_thread.join, 10)
            deadline = time.monotonic() + 60
            while "pandrator.worker" not in self.supervisor.starting_names():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            self.supervisor.request_stop(("pandrator.worker",))
            release.set()
            api_thread.join(30)
            worker_thread.join(30)

        self.assertNotIn("pandrator.worker", calls)

    def test_stop_reaches_every_start_that_waits_for_one_service(self) -> None:
        from pandrator_manager.errors import CancellationRequested

        self.supervisor.register(
            ManagedProcessSpec(
                service_id="slow.service",
                component_id="slow",
                label="Slow",
                executable=sys.executable,
                arguments=("-c", "pass"),
                cwd=str(self.base),
                readiness=HealthProbeSpec(
                    kind="tcp", host="127.0.0.1", port=9, timeout_seconds=0.1
                ),
            )
        )
        entered = threading.Event()
        release = threading.Event()
        outcomes: list[str] = []

        def tracked(spec, *, cancellation=None, **kwargs):
            del spec, kwargs
            entered.set()
            self.assertTrue(release.wait(120))
            cancellation.raise_if_requested()
            outcomes.append("started")

        def start() -> None:
            try:
                self.supervisor.start("slow.service")
            except CancellationRequested:
                outcomes.append("stopped")

        with mock.patch.object(self.supervisor, "_start_one_tracked", side_effect=tracked):
            threads = [threading.Thread(target=start, daemon=True) for _ in range(2)]
            self.addCleanup(release.set)
            for thread in threads:
                thread.start()
                self.addCleanup(thread.join, 10)
                self.assertTrue(entered.wait(30))
            deadline = time.monotonic() + 60
            while len(self.supervisor._starting) < 3:  # one at work, one waiting
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            self.supervisor.request_stop(("slow.service",))
            release.set()
            for thread in threads:
                thread.join(30)

        self.assertEqual(outcomes, ["stopped", "stopped"])
        self.assertEqual(self.supervisor.starting_names(), set())

    def test_stop_on_an_automatic_restart_ends_it(self) -> None:
        spec = ManagedProcessSpec(
            service_id="slow.restart",
            component_id="fixture",
            label="Slow restart",
            executable=sys.executable,
            arguments=("-c", "import time; time.sleep(600)"),
            cwd=str(self.base),
            readiness=HealthProbeSpec(kind="tcp", host="127.0.0.1", port=9, timeout_seconds=0.2),
            startup_timeout_seconds=60,
            shutdown_timeout_seconds=1,
        )
        self.supervisor.register(spec)
        self.supervisor._pending["slow.restart"] = supervisor_runtime._PendingRestart(
            spec=spec,
            restart_count=1,
            due_monotonic=0,
        )
        monitor = threading.Thread(target=self.supervisor.monitor_once, daemon=True)
        self.addCleanup(monitor.join, 10)
        self.addCleanup(self.supervisor.request_stop, ("slow.restart",))
        monitor.start()
        self._wait_for_process("slow.restart")
        client, auth = self._api()
        started = time.monotonic()
        response = client.post(
            "/v1/runtime/stop",
            headers={**auth, "Idempotency-Key": "stop-automatic-restart"},
            json={"service_ids": ["slow.restart"]},
        )
        # It does not wait for the start to give up.
        self.assertLess(time.monotonic() - started, 30)
        monitor.join(30)
        self.assertEqual(200, response.status_code)
        service = response.get_json()["items"][0]
        self.assertFalse(service["desired_running"])
        self.assertIsNone(service["process"])

    def test_stop_ends_an_automatic_restart_within_a_second(self) -> None:
        spec = ManagedProcessSpec(
            service_id="slow.restart",
            component_id="fixture",
            label="Slow restart",
            executable=sys.executable,
            arguments=("-c", "import time; time.sleep(600)"),
            cwd=str(self.base),
            readiness=HealthProbeSpec(kind="tcp", host="127.0.0.1", port=9, timeout_seconds=0.2),
            startup_timeout_seconds=30,
            shutdown_timeout_seconds=1,
        )
        self.supervisor.register(spec)
        self.supervisor._pending["slow.restart"] = supervisor_runtime._PendingRestart(
            spec=spec,
            restart_count=1,
            due_monotonic=0,
        )
        monitor = threading.Thread(target=self.supervisor.monitor_once, daemon=True)
        self.addCleanup(monitor.join, 10)
        self.addCleanup(self.supervisor.request_stop, ("slow.restart",))
        monitor.start()
        deadline = time.monotonic() + 60
        while not any(
            service.id == "slow.restart" and service.process is not None
            for service in self.application.store.list_services()
        ):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)

        started = time.monotonic()
        stopped = self.supervisor.stop("slow.restart")

        self.assertLess(time.monotonic() - started, 1.5)
        monitor.join(30)
        self.assertFalse(monitor.is_alive())
        self.assertFalse(stopped.desired_running)
        self.assertEqual(HealthState.STOPPED, stopped.health.state)
        self.assertIsNone(stopped.process)

    def test_resume_keeps_original_running_intent(self) -> None:
        self._resume(rollback=False)

    def test_resumed_failure_restores_original_running_intent(self) -> None:
        self._resume(rollback=True)

    def _work_with_short_pauses(self) -> None:
        for name, seconds in (("FIRST_RETRY_SECONDS", 0.05), ("LONGEST_RETRY_SECONDS", 0.2)):
            pause = mock.patch.object(engine_module, name, seconds)
            pause.start()
            self.addCleanup(pause.stop)

    def _ended(self, application, operation_id) -> OperationState:
        # A full disk refuses twelve times here, which took 21 s on a slow computer.
        deadline = time.monotonic() + 120
        while True:
            # SQLite can refuse a reader while another connection closes the file.
            with contextlib.suppress(sqlite3.OperationalError):
                state = application.store.get_operation(operation_id).state
                if state in TERMINAL_OPERATION_STATES:
                    return state
            self.assertLess(time.monotonic(), deadline, "the operation does not end")
            time.sleep(0.05)

    def _full_disk(self, application) -> threading.Event:
        """While the event is set, the Manager's database takes nothing new."""

        full = threading.Event()
        refused = []
        transaction = application.store.transaction

        def refuse_to_write(*, write: bool = False):
            if write and full.is_set():
                refused.append(1)
                if len(refused) == 12:
                    full.clear()  # Somebody made room.
                raise sqlite3.OperationalError("database or disk is full")
            return transaction(write=write)

        store = mock.patch.object(application.store, "transaction", side_effect=refuse_to_write)
        store.start()
        self.addCleanup(store.stop)
        return full

    def test_an_operation_ends_by_itself_when_the_disk_has_room_again(self) -> None:
        self._install()
        self._commit("two")
        self._work_with_short_pauses()
        full = self._full_disk(self.application)

        class DiskFills(FilesystemTaskHandler):
            def _execute_activate_component(self, execution, task):
                result = super()._execute_activate_component(execution, task)
                full.set()
                return result

        operation = self._submit(OperationKind.UPDATE)
        engine = self._engine(self.application, self.supervisor, handler=DiskFills())
        engine.start()
        # Once the disk has room, the second attempt fills it up no more.
        deadline = time.monotonic() + 30
        while not full.is_set():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        engine.task_handler = FilesystemTaskHandler()
        self.assertEqual(self._ended(self.application, operation.id), OperationState.SUCCEEDED)
        self._assert_running(self.supervisor)
        active = active_component_path(self.application.context.layout, "fixture")
        assert active is not None
        self.assertEqual((active / "marker.txt").read_text(), "two")

    def test_undoing_goes_on_by_itself_when_the_disk_has_room_again(self) -> None:
        self._install()
        self._commit("two")
        self._work_with_short_pauses()
        full = self._full_disk(self.application)

        class DiskFills(FilesystemTaskHandler):
            def _execute_validate_service(self, execution, task):
                raise RuntimeError("the new version does not start")

            def _rollback_activate_component(self, execution, task, result):
                super()._rollback_activate_component(execution, task, result)
                if not full.is_set():
                    full.set()

        operation = self._submit(OperationKind.UPDATE)
        handler = DiskFills()
        engine = self._engine(self.application, self.supervisor, handler=handler)
        engine.start()
        deadline = time.monotonic() + 30
        while not full.is_set():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        engine.task_handler = FilesystemTaskHandler()
        self.assertEqual(self._ended(self.application, operation.id), OperationState.FAILED)
        self.assertEqual(
            active_component_path(self.application.context.layout, "fixture"), self.original_slot
        )
        self._assert_running(self.supervisor)

    def _contract(self, _layout, component_id, resolved):
        """A launch contract that says which version and which choice it is for."""

        spec = self._spec(self.application, component_id)
        return spec.model_copy(
            update={"arguments": (*spec.arguments, resolved.compute.value, spec.cwd)}
        )

    def _first_start_cut_off(self, *, choice: ComputeVariant, kind: OperationKind, cut: str):
        """An operation loses power in one task; then the Manager starts again."""

        class PowerCut(FilesystemTaskHandler):
            def execute(self, execution, task):
                result = super().execute(execution, task)
                if task.kind == cut:
                    raise _StopInterrupted()
                return result

        found = {item: (True, "fixture") for item in ComputeVariant}
        for patched in (
            mock.patch.object(daemon, "component_runtime_spec", side_effect=self._contract),
            mock.patch("pandrator_manager.components.host.detect_compute", return_value=found),
            mock.patch("pandrator_manager.preflight.detect_compute", return_value=found),
        ):
            patched.start()
            self.addCleanup(patched.stop)
        operation = self._submit(
            kind, DesiredComponentState(compute=choice, options={"start_after_install": True})
        )
        engine = self._engine(self.application, self.supervisor, handler=PowerCut())
        engine.service_spec_factory = lambda component_id, resolved: self._contract(
            None, component_id, resolved
        )
        write = activation_tasks._atomic_json

        def write_or_lose_power(path, payload):
            if cut == "pointer" and path.name == "current.json":
                raise _StopInterrupted()
            write(path, payload)

        with (
            mock.patch.object(activation_tasks, "_atomic_json", side_effect=write_or_lose_power),
            self.assertRaises(_StopInterrupted),
        ):
            engine._execute(operation.id)
        self.supervisor.shutdown(stop_children=True)

        self.application = create_application(self.base / "workspace", registry=self.registry)
        self.supervisor = self._supervisor(self.application)
        self.supervisor.register_many(
            daemon.installed_component_runtime_specs(
                self.application, self.application.context.layout
            )
        )
        resumed = self._engine(self.application, self.supervisor)
        resumed.service_spec_factory = engine.service_spec_factory
        return operation, resumed

    def test_a_first_start_with_a_choice_of_ones_own_goes_on_after_a_power_cut(self) -> None:
        # On this computer the Manager would choose the graphics card by itself.
        operation, engine = self._first_start_cut_off(
            choice=ComputeVariant.CPU, kind=OperationKind.INSTALL, cut="validate_service"
        )
        engine.start()
        self.assertEqual(self._ended(self.application, operation.id), OperationState.SUCCEEDED)
        self._assert_running(self.supervisor)
        spec = self.supervisor.spec("fixture.service")
        assert spec is not None
        self.assertIn("cpu", spec.arguments)

    def test_undoing_after_a_power_cut_puts_the_earlier_choice_back(self) -> None:
        self._install()
        original = self.supervisor.spec("fixture.service")
        for cut in ("pointer", "activate_component", "validate_service"):
            with self.subTest(cut=cut):
                self._commit(f"two for {cut}")
                operation, engine = self._first_start_cut_off(
                    choice=ComputeVariant.CUDA, kind=OperationKind.UPDATE, cut=cut
                )
                self.application.store.request_cancellation(operation.id)
                engine.start()
                self.assertEqual(
                    self._ended(self.application, operation.id), OperationState.CANCELLED
                )
                self.assertEqual(
                    active_component_path(self.application.context.layout, "fixture"),
                    self.original_slot,
                )
                self.assertEqual(self.supervisor.spec("fixture.service"), original)
                self._assert_running(self.supervisor)
                self.assertTrue(engine.shutdown(timeout=30))

    def _half_undone(self):
        """An update that fails, and a folder that is in use when it is undone."""

        self._install()
        self._commit("two")
        operation = self._submit(OperationKind.UPDATE)
        handler = FilesystemTaskHandler()
        validate = mock.patch.object(
            handler, "_execute_validate_service", side_effect=ServiceFailure("It did not start.")
        )
        undo = mock.patch.object(
            handler,
            "_rollback_activate_component",
            side_effect=PermissionError(13, "being used by another process"),
        )
        engine = self._engine(self.application, self.supervisor, handler=handler)
        self.application.attach_operation_queue(engine)
        with validate, undo:
            engine.start()
            self.assertEqual(
                self._ended(self.application, operation.id), OperationState.RECOVERY_REQUIRED
            )
        return operation, engine

    def _ask(self, operation, what: str):
        client, auth = self._api()
        return client.post(
            f"/v1/operations/{operation.id}/{what}",
            headers={**auth, "Idempotency-Key": str(uuid.uuid4())},
            json={},
        )

    def test_undoing_that_failed_once_can_be_finished(self) -> None:
        operation, _engine = self._half_undone()
        recovery = self.application.store.get_operation(operation.id).recovery
        self.assertEqual(["finish_undo"], recovery.get("actions"))
        self.assertEqual(
            [
                "Fixture service could not go back to the version before. A file could not be "
                "written because another program is using it or a virus scanner blocks it. "
                "Close other programs, then try again."
            ],
            [item["explanation"] for item in recovery["rollback_errors"]],
        )
        self.assertIs(False, recovery["failure"]["retry"])
        self.assertEqual(409, self._ask(operation, "retry").status_code)

        # Meanwhile the earlier version speaks again, from a folder of its own.
        self._assert_running(self.supervisor)
        answer = self._ask(operation, "finish-undo")
        self.assertEqual(202, answer.status_code)
        self.assertEqual("rolling_back", answer.get_json()["state"])
        self.assertEqual(self._ended(self.application, operation.id), OperationState.FAILED)
        record = self.application.store.get_operation(operation.id)
        self.assertEqual([], record.recovery["rollback_errors"])
        self.assertNotIn("actions", record.recovery)
        self.assertEqual("It did not start.", record.error_message)
        self.assertEqual(
            active_component_path(self.application.context.layout, "fixture"), self.original_slot
        )
        self._assert_running(self.supervisor)
        self.assertEqual(409, self._ask(operation, "finish-undo").status_code)
        self.assertEqual(201, self._ask(operation, "retry").status_code)

    def test_what_an_earlier_manager_left_half_undone_can_be_finished_too(self) -> None:
        operation, engine = self._half_undone()
        self.assertTrue(engine.shutdown(timeout=30))
        record = self.application.store.get_operation(operation.id)
        record.recovery = {
            "failure": {"explanation": "It did not start.", "retry": True},
            "rollback_errors": [
                {key: item[key] for key in ("task_id", "error")}
                for item in record.recovery["rollback_errors"]
            ],
        }
        self.application.store.update_operation(record)
        again = self._engine(self.application, self.supervisor)
        self.application.attach_operation_queue(again)
        again.start()
        offered = self.application.store.get_operation(operation.id).recovery
        self.assertEqual(["finish_undo"], offered["actions"])
        self.assertTrue(
            offered["rollback_errors"][0]["explanation"].startswith(
                "Fixture service could not go back to the version before."
            )
        )

        # Once the same program was changed again, going back would undo that.
        repaired = self._submit(OperationKind.REPAIR)
        self.assertEqual(self._ended(self.application, repaired.id), OperationState.SUCCEEDED)
        # That counts as later also when the clock was set back in between.
        with self.application.store.transaction(write=True) as connection:
            connection.execute(
                "UPDATE operations SET created_at=0 WHERE operation_id=?", (repaired.id,)
            )
        # It may be changed after the first look, and by the oldest of a great many.
        with mock.patch.object(application_module, "can_undo", side_effect=[True, False]):
            self.assertEqual(409, self._ask(operation, "finish-undo").status_code)
        with mock.patch.object(self.application.store, "list_operations", return_value=[]):
            self.assertEqual(409, self._ask(operation, "finish-undo").status_code)
        client, auth = self._api()
        listed = client.get("/v1/operations", headers=auth).get_json()["items"]
        said = next(item for item in listed if item["id"] == operation.id)
        self.assertNotIn("actions", said["recovery"])
        self.assertEqual(
            self.application.store.get_operation(operation.id).state,
            OperationState.RECOVERY_REQUIRED,
        )

    def test_cancel_after_recovery_uses_empty_receipt_journal(self) -> None:
        operation = self._interrupt()
        journal = self._journal(operation)
        original = journal.read_bytes()
        # Native archive staging replaces this component directory. The
        # service journal must survive that scope's cleanup.
        component_staging = self.application.context.layout.staging / operation.id / "fixture"
        component_staging.mkdir(exist_ok=True)
        (component_staging / "partial-output").write_text("fixture")
        shutil.rmtree(component_staging)
        self.assertEqual(journal.read_bytes(), original)
        application, supervisor = self._reopen()
        engine = self._engine(application, supervisor)
        engine._recover_interrupted()
        self.assertTrue(application.store.request_cancellation(operation.id))
        engine._execute(operation.id)
        self.assertEqual(
            application.store.get_operation(operation.id).state, OperationState.CANCELLED
        )
        stopped = self._stop_record(application, operation.id)
        self.assertEqual(stopped.state, TaskState.ROLLED_BACK)
        self.assertEqual(stopped.attempt, 1)
        self.assertEqual(stopped.result, {})
        for record in application.store.operation_tasks(operation.id):
            if record.attempt == 0:
                self.assertEqual(record.state, TaskState.PENDING)
        self._assert_running(supervisor)
        self.assertEqual(supervisor.spec("fixture.service"), self.original_spec)
        self.assertEqual(
            active_component_path(application.context.layout, "fixture"), self.original_slot
        )
        self.assertEqual(application.store.configuration_revision(), 1)
        self.assertFalse(journal.exists())

    def test_journal_write_failure_does_not_stop_original_child(self) -> None:
        self._install()
        self._commit("two")
        operation = self._submit(OperationKind.UPDATE)
        with mock.patch.object(
            service_tasks, "_atomic_json", side_effect=OSError("fixture disk failure")
        ):
            self._engine(self.application, self.supervisor)._execute(operation.id)
        self.assertEqual(
            self.application.store.get_operation(operation.id).state, OperationState.FAILED
        )
        self._assert_running(self.supervisor)
        self.assertIs(self.supervisor._runtime["fixture.service"].process, self.original_process)
        self.assertEqual(self.application.store.configuration_revision(), 1)

    def _assert_invalid_journal(self, replacement) -> None:
        operation = self._interrupt()
        journal = self._journal(operation)
        payload = json.loads(journal.read_text())
        journal.write_text(replacement(payload), encoding="utf-8")
        evidence = journal.read_bytes()
        application, supervisor = self._reopen()
        engine = self._engine(application, supervisor)
        engine._recover_interrupted()
        with (
            mock.patch.object(supervisor, "start", wraps=supervisor.start) as start,
            mock.patch.object(supervisor, "stop", wraps=supervisor.stop) as stop,
        ):
            engine._execute(operation.id)
        start.assert_not_called()
        stop.assert_not_called()
        self.assertEqual(
            application.store.get_operation(operation.id).state, OperationState.RECOVERY_REQUIRED
        )
        self.assertEqual(journal.read_bytes(), evidence)
        self.assertEqual(application.store.configuration_revision(), 1)
        self.assertEqual(
            active_component_path(application.context.layout, "fixture"), self.original_slot
        )

    def test_corrupt_journal_preserves_recovery_evidence(self) -> None:
        self._assert_invalid_journal(lambda _payload: "{broken")

    def test_foreign_operation_journal_is_not_replayed(self) -> None:
        def foreign(payload):
            payload["operation_id"] = str(uuid.uuid4())
            return json.dumps(payload)

        self._assert_invalid_journal(foreign)

    def test_string_running_flag_is_not_treated_as_truthy_intent(self) -> None:
        def invalid_flag(payload):
            payload["was_running"] = "false"
            return json.dumps(payload)

        self._assert_invalid_journal(invalid_flag)

    def test_unavailable_supervisor_keeps_recovery_journal(self) -> None:
        operation = self._interrupt()
        journal = self._journal(operation)
        evidence = journal.read_bytes()
        application, _supervisor = self._reopen()
        engine = self._engine(application, None)
        engine._recover_interrupted()
        engine._execute(operation.id)
        self.assertEqual(
            application.store.get_operation(operation.id).state, OperationState.RECOVERY_REQUIRED
        )
        self.assertEqual(journal.read_bytes(), evidence)
        self.assertEqual(application.store.configuration_revision(), 1)

    def test_legacy_empty_receipt_without_journal_keeps_noop_behavior(self) -> None:
        self._install()
        self._commit("two")
        operation = self._submit(OperationKind.UPDATE)
        record = self._stop_record(self.application, operation.id)
        execution = OperationTaskContext(
            context=self.application.context,
            store=self.application.store,
            registry=self.registry,
            supervisor=self.supervisor,
            operation=self.application.store.get_operation(operation.id),
            plan=self.application.store.get_plan(operation.plan_id),
            prior_results={},
            cancellation=CancellationToken(),
        )
        with mock.patch.object(self.supervisor, "start", wraps=self.supervisor.start) as start:
            FilesystemTaskHandler()._rollback_stop_service(execution, record.task, {})
        start.assert_not_called()
        self._assert_running(self.supervisor)

    @staticmethod
    def _validation_record(application, operation_id):
        return next(
            record
            for record in application.store.operation_tasks(operation_id)
            if record.task.kind == "validate_service"
        )

    @staticmethod
    def _reap(process) -> None:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)

    def _interrupt_validation(self, *, starting=False):
        self._install()
        self._commit("two")
        operation = self._submit(OperationKind.UPDATE)
        engine = self._engine(
            self.application,
            self.supervisor,
            handler=None if starting else _ValidationInterruptedHandler(),
        )
        emit = self.application.context.event_sink.emit

        def interrupt_start(event_type, *args, **kwargs):
            emit(event_type, *args, **kwargs)
            if event_type == "service.starting":
                raise _StopInterrupted()

        with (
            mock.patch.object(
                self.application.context.event_sink,
                "emit",
                side_effect=interrupt_start if starting else emit,
            ),
            self.assertRaises(_StopInterrupted),
        ):
            engine._execute(operation.id)
        process = self.supervisor._runtime["fixture.service"].process
        assert process is not None
        self.replacement_process = process
        self.addCleanup(self._reap, self.replacement_process)
        self.assertIsNone(self.replacement_process.poll())
        record = self._validation_record(self.application, operation.id)
        self.assertEqual((record.state, record.attempt, record.result), (TaskState.RUNNING, 1, {}))
        return operation

    def _reopen_validation(self):
        self.supervisor.shutdown(stop_children=False)
        application = create_application(self.base / "workspace", registry=self.registry)
        supervisor = self._supervisor(application)
        supervisor.register(self._spec(application))
        return application, supervisor

    def _assert_original_restored(self, application, supervisor):
        self.assertEqual(application.store.configuration_revision(), 1)
        self.assertEqual(
            active_component_path(application.context.layout, "fixture"), self.original_slot
        )
        self.assertEqual(supervisor.spec("fixture.service"), self.original_spec)
        self._assert_running(supervisor)
        self.assertIsNotNone(self.replacement_process.poll())

    def _resume_validation(self, *, starting=False):
        operation = self._interrupt_validation(starting=starting)
        stored = self.application.store.list_services()[0]
        self.assertIsNotNone(stored.process)
        assert stored.process is not None
        self.assertEqual(stored.process.pid, self.replacement_process.pid)
        if starting:
            assert stored.health is not None
            self.assertEqual(stored.health.state, HealthState.STARTING)
        application, supervisor = self._reopen_validation()
        adopted = supervisor.snapshot()[0].process
        self.assertIsNotNone(adopted)
        assert adopted is not None
        self.assertEqual(adopted.pid, self.replacement_process.pid)
        self.assertEqual(adopted.ownership_token, stored.process.ownership_token)
        engine = self._engine(application, supervisor)
        engine._recover_interrupted()
        engine._execute(operation.id)
        self.assertEqual(
            application.store.get_operation(operation.id).state, OperationState.SUCCEEDED
        )
        self.assertEqual(application.store.configuration_revision(), 2)
        self._assert_running(supervisor)
        active = active_component_path(application.context.layout, "fixture")
        assert active is not None
        self.assertEqual((active / "marker.txt").read_text(), "two")
        self.assertEqual(supervisor.spec("fixture.service"), self._spec(application))
        self.assertIsNotNone(self.replacement_process.poll())
        record = self._validation_record(application, operation.id)
        self.assertEqual(record.attempt, 2)
        assert self.original_spec is not None
        self.assertEqual(record.result["previous_spec"], self.original_spec.model_dump(mode="json"))
        self.assertFalse((application.context.layout.staging / operation.id).exists())

    def test_validation_resume_restarts_adopted_child_and_keeps_original_spec_receipt(self):
        self._resume_validation()

    def test_validation_resume_adopts_child_before_readiness(self):
        self._resume_validation(starting=True)

    def _cancel_validation(self, *, starting=False):
        operation = self._interrupt_validation(starting=starting)
        new_slot = active_component_path(self.application.context.layout, "fixture")
        application, supervisor = self._reopen_validation()
        engine = self._engine(application, supervisor)
        engine._recover_interrupted()
        application.store.request_cancellation(operation.id)
        engine._execute(operation.id)
        self.assertEqual(
            application.store.get_operation(operation.id).state, OperationState.CANCELLED
        )
        self._assert_original_restored(application, supervisor)
        assert new_slot is not None
        self.assertFalse(new_slot.exists())
        self.assertFalse((application.context.layout.staging / operation.id).exists())
        self.assertEqual(self._validation_record(application, operation.id).attempt, 1)

    def test_validation_cancel_restores_previous_spec_and_service(self):
        self._cancel_validation()

    def test_validation_cancel_adopts_and_stops_child_before_readiness(self):
        self._cancel_validation(starting=True)

    def test_validation_receiptless_failure_restores_previous_spec_and_service(self):
        self._install()
        self._commit("two")
        operation = self._submit(OperationKind.UPDATE)
        handles = []
        start = self.supervisor.start

        def observe_start(service_id, **options):
            result = start(service_id, **options)
            process = self.supervisor._runtime[service_id].process
            assert process is not None
            handles.append(process)
            return result

        with mock.patch.object(self.supervisor, "start", side_effect=observe_start):
            self._engine(
                self.application, self.supervisor, handler=_ValidationFailedHandler()
            )._execute(operation.id)
        self.assertEqual(
            self.application.store.get_operation(operation.id).state, OperationState.FAILED
        )
        self.assertEqual(len(handles), 2)  # Replacement launch, then original service restoration.
        self.replacement_process = handles[0]
        self._assert_original_restored(self.application, self.supervisor)
        self.assertEqual(self._validation_record(self.application, operation.id).result, {})
        self.assertFalse((self.application.context.layout.staging / operation.id).exists())

    def test_validation_foreign_journal_keeps_live_child_slot_and_evidence(self):
        operation = self._interrupt_validation()
        directory = self.application.context.layout.staging / operation.id / "service-validation"
        journals = list(directory.glob("*.json"))
        self.assertEqual(len(journals), 1)
        journal = journals[0]
        payload = json.loads(journal.read_text())
        payload["task_id"] = "foreign:validation"
        journal.write_text(json.dumps(payload))
        evidence = journal.read_bytes()
        application, supervisor = self._reopen_validation()
        engine = self._engine(application, supervisor)
        engine._recover_interrupted()
        engine._execute(operation.id)
        self.assertEqual(
            application.store.get_operation(operation.id).state, OperationState.RECOVERY_REQUIRED
        )
        self.assertIsNone(self.replacement_process.poll())
        self.assertEqual(journal.read_bytes(), evidence)
        self.assertEqual(application.store.configuration_revision(), 1)
        self.assertEqual(supervisor.spec("fixture.service"), self._spec(application))
        self.assertNotEqual(
            active_component_path(application.context.layout, "fixture"), self.original_slot
        )

    def test_validation_missing_supervisor_preserves_recorded_child_slot(self):
        operation = self._interrupt_validation(starting=True)
        slot = active_component_path(self.application.context.layout, "fixture")
        application, supervisor = self._reopen_validation()
        engine = self._engine(application, None)
        engine._recover_interrupted()
        application.store.request_cancellation(operation.id)
        engine._execute(operation.id)
        self.assertEqual(
            application.store.get_operation(operation.id).state, OperationState.RECOVERY_REQUIRED
        )
        self.assertEqual(active_component_path(application.context.layout, "fixture"), slot)
        assert slot is not None
        self.assertTrue(slot.exists())
        self.assertIsNone(self.replacement_process.poll())
        self.assertIsNotNone(supervisor.snapshot()[0].process)
        self.assertTrue((application.context.layout.staging / operation.id).exists())

    def test_validation_journal_write_failure_restores_original_service(self):
        self._install()
        self._commit("two")
        operation = self._submit(OperationKind.UPDATE)
        write = service_tasks._atomic_json

        def fail_validation_write(path, payload):
            if path.parent.name == "service-validation":
                raise OSError("injected validation journal publication failure")
            write(path, payload)

        with mock.patch.object(service_tasks, "_atomic_json", side_effect=fail_validation_write):
            self._engine(self.application, self.supervisor)._execute(operation.id)
        self.assertEqual(
            self.application.store.get_operation(operation.id).state, OperationState.FAILED
        )
        self.assertEqual(
            active_component_path(self.application.context.layout, "fixture"), self.original_slot
        )
        self.assertEqual(self.supervisor.spec("fixture.service"), self.original_spec)
        self._assert_running(self.supervisor)
        self.assertFalse((self.application.context.layout.staging / operation.id).exists())

    def test_validation_recovery_foreign_registered_spec_does_not_stop_child(self):
        operation = self._interrupt_validation()
        application, supervisor = self._reopen_validation()
        # A different registered contract must not authorize stopping this child.
        runtime = supervisor._runtime["fixture.service"]
        foreign = runtime.spec.model_copy(update={"label": "Foreign contract"})
        supervisor._specs["fixture.service"] = foreign
        engine = self._engine(application, supervisor)
        engine._recover_interrupted()
        with mock.patch.object(supervisor, "stop", wraps=supervisor.stop) as stop:
            engine._execute(operation.id)
        stop.assert_not_called()
        self.assertEqual(
            application.store.get_operation(operation.id).state, OperationState.RECOVERY_REQUIRED
        )
        self.assertIsNone(self.replacement_process.poll())
        self.assertEqual(supervisor.spec("fixture.service"), foreign)
        self.assertNotEqual(
            active_component_path(application.context.layout, "fixture"), self.original_slot
        )

    def test_replace_callback_is_not_called_for_running_service(self):
        self._install()
        callback = mock.Mock()
        assert self.original_spec is not None
        replacement = self.original_spec.model_copy(update={"label": "New label"})
        with self.assertRaisesRegex(RuntimeError, "Cannot replace running"):
            self.supervisor.replace_spec(replacement, before_replace=callback)
        callback.assert_not_called()
        self.assertEqual(self.supervisor.spec("fixture.service"), self.original_spec)
        assert self.original_process is not None
        self.assertIsNone(self.original_process.poll())

    def test_replace_callback_failure_leaves_spec_unchanged(self):
        self._install()
        self.supervisor.stop("fixture.service")
        assert self.original_spec is not None
        replacement = self.original_spec.model_copy(update={"label": "New label"})

        def fail(previous):
            self.assertEqual(previous, self.original_spec)
            previous.label = "Mutated callback copy"
            raise OSError("injected checkpoint failure")

        with self.assertRaisesRegex(OSError, "injected checkpoint failure"):
            self.supervisor.replace_spec(replacement, before_replace=fail)
        self.assertEqual(self.supervisor.spec("fixture.service"), self.original_spec)
        self.assertIsNone(self.supervisor.snapshot()[0].process)

    def test_starting_identity_save_failure_terminates_new_child(self):
        self._install()
        self.supervisor.stop("fixture.service")
        processes = []
        popen = subprocess.Popen

        def capture(*args, **kwargs):
            process = popen(*args, **kwargs)
            processes.append(process)
            return process

        with (
            mock.patch(
                "pandrator_manager.supervisor.runtime.subprocess.Popen", side_effect=capture
            ),
            mock.patch.object(
                self.application.store,
                "save_service",
                side_effect=OSError("injected identity save failure"),
            ),
            self.assertRaisesRegex(OSError, "injected identity save failure"),
        ):
            self.supervisor.start("fixture.service")
        self.assertEqual(len(processes), 1)
        self.addCleanup(self._reap, processes[0])
        self.assertIsNotNone(processes[0].poll())
        self.assertNotIn("fixture.service", self.supervisor._runtime)
        stored = self.application.store.list_services()[0]
        self.assertIsNone(stored.process)
        self.assertFalse(stored.desired_running)

    def test_readiness_failure_clears_identity_and_preserves_previous_intent(self):
        self._install()
        self.supervisor.stop("fixture.service")
        assert self.original_spec is not None
        for desired in (False, True):
            with self.subTest(desired=desired), socket.socket() as reserved:
                reserved.bind(("127.0.0.1", 0))
                stored = self.application.store.list_services()[0]
                stored.desired_running = desired
                self.application.store.save_service(stored)
                spec = self.original_spec.model_copy(
                    update={
                        "readiness": HealthProbeSpec(kind="tcp", port=reserved.getsockname()[1]),
                        "startup_timeout_seconds": 0.3,
                    }
                )
                self.supervisor.replace_spec(spec)
                with self.assertRaisesRegex(
                    RuntimeError, "did not answer within 0.3 seconds of its start"
                ):
                    self.supervisor.start("fixture.service")
                self.assertNotIn("fixture.service", self.supervisor._runtime)
                failed = self.application.store.list_services()[0]
                self.assertIsNone(failed.process)
                self.assertEqual(failed.desired_running, desired)
                assert failed.health is not None
                self.assertEqual(failed.health.state, HealthState.FAILED)

    def test_cancel_after_validation_journal_before_spec_mutation_restores_original(self):
        self._install()
        self._commit("two")
        operation = self._submit(OperationKind.UPDATE)
        replace = self.supervisor.replace_spec

        def interrupt_after_checkpoint(spec, *, before_replace=None):
            def checkpoint(previous):
                assert before_replace is not None
                before_replace(previous)
                raise _StopInterrupted()

            return replace(spec, before_replace=checkpoint)

        engine = self._engine(self.application, self.supervisor)
        with mock.patch.object(
            self.supervisor, "replace_spec", side_effect=interrupt_after_checkpoint
        ):
            with self.assertRaises(_StopInterrupted):
                engine._execute(operation.id)
        self.assertEqual(self.supervisor.spec("fixture.service"), self.original_spec)
        self.assertIsNone(self.supervisor.snapshot()[0].process)
        new_slot = active_component_path(self.application.context.layout, "fixture")
        application, supervisor = self._reopen_validation()
        engine = self._engine(application, supervisor)
        engine._recover_interrupted()
        application.store.request_cancellation(operation.id)
        engine._execute(operation.id)
        self.assertEqual(
            application.store.get_operation(operation.id).state, OperationState.CANCELLED
        )
        self.assertEqual(supervisor.spec("fixture.service"), self.original_spec)
        self.assertEqual(
            active_component_path(application.context.layout, "fixture"), self.original_slot
        )
        self._assert_running(supervisor)
        assert new_slot is not None
        self.assertFalse(new_slot.exists())
