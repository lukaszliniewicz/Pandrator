from __future__ import annotations

import json
import socket
import tempfile
import threading
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.client import BadStatusLine, RemoteDisconnected
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError, URLError

from pandrator_manager.context import ManagerContext, WorkspaceLayout
from pandrator_manager.models import (
    HealthProbeSpec,
    HealthResult,
    HealthState,
    ManagedProcessSpec,
    ManagedService,
    ProcessIdentity,
    RestartPolicy,
)
from pandrator_manager.state.store import ManagerStore
from pandrator_manager.supervisor import ProcessSupervisor
from pandrator_manager.supervisor import runtime as supervisor_runtime
from pandrator_manager.supervisor.health import probe_health
from pandrator_manager.supervisor.runtime import _PendingRestart, _RuntimeProcess


class _FakeClock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class _MemoryStore:
    def __init__(self) -> None:
        self.services: dict[str, ManagedService] = {}
        self.saved: list[ManagedService] = []
        self.fail_next_save = False

    def list_services(self) -> list[ManagedService]:
        return [service.model_copy(deep=True) for service in self.services.values()]

    def save_service(self, service: ManagedService) -> None:
        if self.fail_next_save:
            self.fail_next_save = False
            raise OSError("simulated store failure")
        saved = service.model_copy(deep=True)
        self.services[service.id] = saved
        self.saved.append(saved)


class SupervisorPersistenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.store = _MemoryStore()
        self.context = ManagerContext(
            layout=WorkspaceLayout.from_value(self.temporary.name),
            environment={},
        )
        self.supervisor = ProcessSupervisor(
            self.context,
            self.store,
            manager_instance_id="manager-test",
            monitor_interval_seconds=1.0,
        )
        self.spec = self._spec()
        self.supervisor.register(self.spec)
        self.runtime = self._runtime(self.spec)
        self.supervisor._runtime[self.spec.service_id] = self.runtime

    @staticmethod
    def _spec(
        service_id: str = "fixture.service",
        *,
        health_failure_threshold: int = 3,
        stable_after_seconds: float = 60.0,
    ) -> ManagedProcessSpec:
        return ManagedProcessSpec(
            service_id=service_id,
            component_id="fixture",
            label="Fixture service",
            executable="fixture-service",
            readiness=HealthProbeSpec(),
            restart=RestartPolicy(
                maximum_restarts=3,
                base_backoff_seconds=0,
                maximum_backoff_seconds=0,
                health_failure_threshold=health_failure_threshold,
                stable_after_seconds=stable_after_seconds,
            ),
        )

    @staticmethod
    def _identity(manager_instance_id: str = "manager-test") -> ProcessIdentity:
        return ProcessIdentity(
            pid=12345,
            create_time=100.0,
            executable="/usr/bin/fixture-service",
            manager_instance_id=manager_instance_id,
            ownership_token="a" * 32,
            process_group_id=12345,
            session_id=12345,
        )

    def _runtime(
        self,
        spec: ManagedProcessSpec,
        *,
        restart_count: int = 0,
        started_monotonic: float = 100.0,
    ) -> _RuntimeProcess:
        return _RuntimeProcess(
            spec=spec,
            identity=self._identity(),
            process=None,
            log_handle=None,
            started_monotonic=started_monotonic,
            restart_count=restart_count,
        )

    def _service(
        self,
        *,
        health_state: HealthState = HealthState.HEALTHY,
        message: str = "",
        restart_count: int = 0,
        service_id: str | None = None,
    ) -> ManagedService:
        service_id = service_id or self.spec.service_id
        return ManagedService(
            id=service_id,
            component_id="fixture",
            service_key=service_id,
            desired_running=True,
            endpoint="http://127.0.0.1:12345",
            port=12345,
            capabilities=("fixture",),
            health=HealthResult(
                state=health_state,
                service_id=service_id,
                protocol_version="v1",
                message=message,
                checked_at=datetime(2026, 10, 2, tzinfo=timezone.utc),
                details={"ready": True, "count": 1},
            ),
            process=self._identity(),
            restart_count=restart_count,
        )

    def test_a_dead_process_is_stored_stopped_when_services_are_registered(self) -> None:
        existing = self._service()
        self.store.save_service(existing)
        self.store.saved.clear()
        self.supervisor._runtime.clear()
        self.supervisor._specs.clear()
        with (
            mock.patch(
                "pandrator_manager.supervisor.runtime.validate_identity",
                return_value=None,
            ),
            mock.patch.object(self.supervisor, "_token_processes", return_value=[]),
        ):
            self.supervisor.register(self.spec)

        self.assertEqual(len(self.store.saved), 1)
        stored = self.store.saved[0]
        self.assertIsNone(stored.process)
        self.assertEqual(HealthState.STOPPED, stored.health.state)
        self.assertIsNone(stored.failure)
        self.assertTrue(stored.desired_running)
        snapshot = self.supervisor.snapshot()[0]
        self.assertIsNone(snapshot.process)
        self.assertEqual(HealthState.STOPPED, snapshot.health.state)

    def test_restore_takes_the_lifecycle_lock_for_each_service_only(self) -> None:
        class RecordingLock:
            def __init__(self) -> None:
                self.depth = 0
                self.max_depth = 0
                self.events: list[str] = []

            def __enter__(self):
                self.depth += 1
                self.max_depth = max(self.max_depth, self.depth)
                self.events.append("enter")
                return self

            def __exit__(self, *_args):
                self.events.append("exit")
                self.depth -= 1
                return False

        second_spec = self._spec("other.service")
        self.supervisor.register(second_spec)
        for spec in (self.spec, second_spec):
            self.store.save_service(
                ManagedService(
                    id=spec.service_id,
                    component_id=spec.component_id,
                    service_key=spec.service_id,
                    desired_running=True,
                    health=HealthResult(
                        state=HealthState.STOPPED,
                        service_id=spec.service_id,
                    ),
                )
            )
        self.supervisor._runtime.clear()
        lock = RecordingLock()
        started: list[str] = []

        def start_one(spec, **_kwargs):
            started.append(spec.service_id)
            lock.events.append(f"start:{spec.service_id}")
            return self._service(service_id=spec.service_id)

        with mock.patch.object(self.supervisor, "_start_one", side_effect=start_one):
            failures = self.supervisor.restore_desired(lifecycle_lock=lock)

        self.assertEqual({}, failures)
        self.assertEqual(1, lock.max_depth)
        self.assertEqual(0, lock.depth)
        self.assertEqual(
            [
                "enter",
                f"start:{self.spec.service_id}",
                "exit",
                "enter",
                f"start:{second_spec.service_id}",
                "exit",
            ],
            lock.events,
        )

    def test_one_failing_check_does_not_stop_the_other_services(self) -> None:
        other_spec = self._spec("other.service").model_copy(
            update={
                "restart": RestartPolicy(
                    maximum_restarts=3,
                    base_backoff_seconds=0,
                    maximum_backoff_seconds=0,
                    health_failure_threshold=10,
                    stable_after_seconds=60.0,
                )
            }
        )
        self.supervisor.register(other_spec)
        other_runtime = self._runtime(other_spec)
        self.supervisor._runtime[other_spec.service_id] = other_runtime
        clock = _FakeClock(100.0)
        calls_for: list[str] = []

        def probe(spec):
            calls_for.append(spec.service_id)
            if spec.service_id == self.spec.service_id:
                raise RuntimeError("Unable to inspect the process.")
            return HealthResult(
                state=HealthState.UNHEALTHY,
                service_id=spec.service_id,
                message="refused",
                details={"failure": "refused"},
            )

        with self._supervised(clock, probe) as calls:
            with (
                self.assertLogs(level="ERROR"),
                self.assertRaisesRegex(RuntimeError, "Unable to inspect"),
            ):
                self._tick(clock, 101, 101)
            self.assertEqual([self.spec.service_id, other_spec.service_id], calls_for)
            self.assertIn(self.spec.service_id, self.supervisor._check_retry_until)
            self._tick(clock, 102, 102)
            self.assertEqual(
                [
                    self.spec.service_id,
                    other_spec.service_id,
                    other_spec.service_id,
                ],
                calls_for,
            )
            clock.now = 107.0
            with (
                self.assertLogs(level="ERROR"),
                self.assertRaisesRegex(RuntimeError, "Unable to inspect"),
            ):
                self._tick(clock, 107, 107)
        self.assertEqual(
            [
                self.spec.service_id,
                other_spec.service_id,
                other_spec.service_id,
                self.spec.service_id,
                other_spec.service_id,
            ],
            calls_for,
        )
        calls.terminate.assert_not_called()

    def test_a_queued_restart_of_an_unregistered_service_is_dropped(self) -> None:
        self.supervisor._runtime.clear()
        self.supervisor._pending[self.spec.service_id] = _PendingRestart(
            spec=self.spec,
            restart_count=1,
            due_monotonic=0,
        )
        self.supervisor._specs.pop(self.spec.service_id)
        with mock.patch.object(self.supervisor, "_start_one") as start:
            self.supervisor.monitor_once()
        start.assert_not_called()
        self.assertNotIn(self.spec.service_id, self.supervisor._pending)

    def test_a_queued_restart_starts_the_registered_specification_now(self) -> None:
        self.supervisor._runtime.clear()
        self.supervisor._pending[self.spec.service_id] = _PendingRestart(
            spec=self.spec,
            restart_count=1,
            due_monotonic=0,
        )
        replacement = self.spec.model_copy(update={"label": "Replacement service"})
        self.supervisor.replace_spec(replacement)

        with mock.patch.object(
            self.supervisor,
            "_start_one",
            return_value=self._service(),
        ) as start:
            self.supervisor.monitor_once()

        start.assert_called_once()
        self.assertEqual(replacement, start.call_args.args[0])

    def test_a_service_that_comes_back_is_never_taken_for_gone(self) -> None:
        name = {self.spec.service_id}
        self.supervisor._runtime.clear()
        self.store.save_service(self._service().model_copy(update={"process": None}))
        self.assertFalse(self.supervisor.runs_or_comes_back(name))
        self.supervisor._pending[self.spec.service_id] = _PendingRestart(
            spec=self.spec, restart_count=1, due_monotonic=0
        )
        self.assertTrue(self.supervisor.runs_or_comes_back(name))
        self.assertFalse(self.supervisor.runs_or_comes_back({"another.service"}))
        answers: list[bool] = []

        def start(*_args, **_options) -> ManagedService:
            # Another thread asks in the middle of the restart.
            asking = threading.Thread(
                target=lambda: answers.append(self.supervisor.runs_or_comes_back(name))
            )
            asking.start()
            asking.join(30)
            return self._service()

        with (
            mock.patch.object(supervisor_runtime, "READ_WAIT_SECONDS", 0.05),
            mock.patch.object(self.supervisor, "_start_one_tracked", side_effect=start),
        ):
            self.supervisor.monitor_once()
        self.assertEqual([True], answers)

    def test_persistence_interval_defaults_to_five_minutes_and_is_clamped(self) -> None:
        defaulted = ProcessSupervisor(
            self.context,
            self.store,
            manager_instance_id="manager-default",
        )
        self.assertEqual(defaulted.persistence_interval_seconds, 300.0)

        clamped = ProcessSupervisor(
            self.context,
            self.store,
            manager_instance_id="manager-clamped",
            monitor_interval_seconds=75.0,
            persistence_interval_seconds=10.0,
        )
        self.assertEqual(clamped.persistence_interval_seconds, 75.0)

    def test_monitor_probes_each_tick_and_persists_first_and_five_minute_boundary(self):
        clock = _FakeClock()
        checked_at = datetime(2026, 10, 2, tzinfo=timezone.utc)
        checked_times = iter(checked_at + timedelta(seconds=offset) for offset in range(3))

        def probe(_spec: ManagedProcessSpec) -> HealthResult:
            return HealthResult(
                state=HealthState.HEALTHY,
                service_id=self.spec.service_id,
                checked_at=next(checked_times),
                details={"ready": True},
            )

        with (
            mock.patch(
                "pandrator_manager.supervisor.runtime.time.monotonic",
                side_effect=clock,
            ),
            mock.patch(
                "pandrator_manager.supervisor.runtime.validate_identity",
                return_value=object(),
            ),
            mock.patch(
                "pandrator_manager.supervisor.runtime.probe_health", side_effect=probe
            ) as probe_mock,
        ):
            self.supervisor.monitor_once()
            self.assertEqual(len(self.store.saved), 1)

            clock.now = 399.999
            self.supervisor.monitor_once()
            self.assertEqual(len(self.store.saved), 1)

            clock.now = 400.0
            self.supervisor.monitor_once()

        self.assertEqual(len(self.store.saved), 2)
        self.assertEqual(probe_mock.call_count, 3)
        self.assertGreater(
            self.store.saved[1].health.checked_at,
            self.store.saved[0].health.checked_at,
        )

    def test_every_meaningful_service_field_change_saves_promptly(self) -> None:
        clock = _FakeClock()
        original = self._service()
        changes = {
            "id": lambda service: setattr(service, "id", "changed.service"),
            "component_id": lambda service: setattr(service, "component_id", "changed"),
            "service_key": lambda service: setattr(service, "service_key", "changed"),
            "desired_running": lambda service: setattr(service, "desired_running", False),
            "endpoint": lambda service: setattr(service, "endpoint", "http://127.0.0.1:12346"),
            "port": lambda service: setattr(service, "port", 12346),
            "capabilities": lambda service: setattr(service, "capabilities", ("changed",)),
            "health.state": lambda service: setattr(service.health, "state", HealthState.DEGRADED),
            "health.service_id": lambda service: setattr(
                service.health, "service_id", "changed.service"
            ),
            "health.protocol_version": lambda service: setattr(
                service.health, "protocol_version", "v2"
            ),
            "health.message": lambda service: setattr(service.health, "message", "changed"),
            "health.details": lambda service: service.health.details.update({"count": 2}),
            "process.pid": lambda service: setattr(service.process, "pid", 12346),
            "process.create_time": lambda service: setattr(service.process, "create_time", 101.0),
            "process.executable": lambda service: setattr(
                service.process, "executable", "/usr/bin/changed-service"
            ),
            "process.manager_instance_id": lambda service: setattr(
                service.process, "manager_instance_id", "manager-changed"
            ),
            "process.ownership_token": lambda service: setattr(
                service.process, "ownership_token", "b" * 32
            ),
            "process.process_group_id": lambda service: setattr(
                service.process, "process_group_id", 12346
            ),
            "process.session_id": lambda service: setattr(service.process, "session_id", 12346),
            "restart_count": lambda service: setattr(service, "restart_count", 1),
        }

        with mock.patch(
            "pandrator_manager.supervisor.runtime.time.monotonic",
            side_effect=clock,
        ):
            self.supervisor._save_runtime_service(self.runtime, original, force=True)
            for name, change in changes.items():
                with self.subTest(field=name):
                    candidate = self.runtime.last_persisted_service.model_copy(deep=True)
                    change(candidate)
                    previous_count = len(self.store.saved)
                    self.supervisor._save_runtime_service(self.runtime, candidate)
                    self.assertEqual(len(self.store.saved), previous_count + 1)

    def test_unhealthy_and_recovered_health_are_persisted_immediately(self) -> None:
        clock = _FakeClock()
        self.supervisor._save_runtime_service(
            self.runtime,
            self._service(),
            force=True,
        )
        unhealthy = HealthResult(
            state=HealthState.UNHEALTHY,
            service_id=self.spec.service_id,
            message="probe failed",
            details={"reason": "connection refused"},
        )
        recovered = HealthResult(
            state=HealthState.HEALTHY,
            service_id=self.spec.service_id,
            details={"ready": True},
        )
        with (
            mock.patch(
                "pandrator_manager.supervisor.runtime.time.monotonic",
                side_effect=clock,
            ),
            mock.patch(
                "pandrator_manager.supervisor.runtime.validate_identity",
                return_value=object(),
            ),
            mock.patch(
                "pandrator_manager.supervisor.runtime.probe_health",
                side_effect=[unhealthy, recovered],
            ) as probe,
        ):
            clock.now = 101.0
            self.supervisor.monitor_once()
            clock.now = 102.0
            self.supervisor.monitor_once()

        self.assertEqual(probe.call_count, 2)
        self.assertEqual(len(self.store.saved), 3)
        self.assertEqual(self.store.saved[1].health.state, HealthState.UNHEALTHY)
        self.assertEqual(self.store.saved[1].health.message, "probe failed")
        self.assertEqual(self.store.saved[2].health.state, HealthState.HEALTHY)

    def test_failure_threshold_and_restart_schedule_run_during_persistence_cooldown(self):
        spec = self._spec(health_failure_threshold=2)
        self.supervisor._runtime.pop(self.spec.service_id)
        self.supervisor.replace_spec(spec)
        runtime = self._runtime(spec)
        self.supervisor._runtime[spec.service_id] = runtime
        self.supervisor._save_runtime_service(
            runtime,
            self._service(service_id=spec.service_id),
            force=True,
        )
        unhealthy = HealthResult(
            state=HealthState.UNHEALTHY,
            service_id=spec.service_id,
            message="still down",
        )
        clock = _FakeClock()
        with (
            mock.patch(
                "pandrator_manager.supervisor.runtime.time.monotonic",
                side_effect=clock,
            ),
            mock.patch(
                "pandrator_manager.supervisor.runtime.validate_identity",
                return_value=object(),
            ),
            mock.patch(
                "pandrator_manager.supervisor.runtime.probe_health",
                return_value=unhealthy,
            ) as probe,
            mock.patch.object(self.supervisor, "_terminate") as terminate,
            mock.patch.object(self.supervisor, "_start_one") as restart,
        ):
            clock.now = 101.0
            self.supervisor.monitor_once()
            self.assertIn(spec.service_id, self.supervisor._runtime)

            clock.now = 102.0
            self.supervisor.monitor_once()
            self.assertNotIn(spec.service_id, self.supervisor._runtime)
            self.assertIn(spec.service_id, self.supervisor._pending)
            terminate.assert_called_once_with(runtime)

            clock.now = 103.0
            self.supervisor.monitor_once()

        self.assertEqual(probe.call_count, 2)
        restart.assert_called_once_with(spec, restart_count=1, cancellation=mock.ANY)

    def test_stable_runtime_restart_count_reset_saves_immediately(self) -> None:
        spec = self._spec(stable_after_seconds=5.0)
        self.supervisor._runtime.pop(self.spec.service_id)
        self.supervisor.replace_spec(spec)
        runtime = self._runtime(
            spec,
            restart_count=2,
            started_monotonic=90.0,
        )
        self.supervisor._runtime[spec.service_id] = runtime
        clock = _FakeClock(100.0)
        healthy = HealthResult(
            state=HealthState.HEALTHY,
            service_id=spec.service_id,
        )
        initial = self._service(service_id=spec.service_id, restart_count=2)
        initial.health = healthy
        self.supervisor._save_runtime_service(runtime, initial, force=True)
        with (
            mock.patch(
                "pandrator_manager.supervisor.runtime.time.monotonic",
                side_effect=clock,
            ),
            mock.patch(
                "pandrator_manager.supervisor.runtime.validate_identity",
                return_value=object(),
            ),
            mock.patch("pandrator_manager.supervisor.runtime.probe_health", return_value=healthy),
        ):
            self.supervisor.monitor_once()

        self.assertEqual(runtime.restart_count, 0)
        self.assertEqual(len(self.store.saved), 2)
        self.assertEqual(self.store.saved[-1].restart_count, 0)

    def test_failed_save_does_not_poison_cache_and_is_retried(self) -> None:
        clock = _FakeClock()
        service = self._service()
        self.store.fail_next_save = True
        with mock.patch(
            "pandrator_manager.supervisor.runtime.time.monotonic",
            side_effect=clock,
        ):
            with self.assertRaisesRegex(OSError, "simulated store failure"):
                self.supervisor._save_runtime_service(self.runtime, service)

            self.assertIsNone(self.runtime.last_persisted_service)
            self.assertIsNone(self.runtime.last_persisted_monotonic)
            self.supervisor._save_runtime_service(self.runtime, service)

        self.assertEqual(len(self.store.saved), 1)
        self.assertEqual(self.runtime.last_persisted_service, service)

    def test_runtimes_and_persisted_snapshots_do_not_share_mutable_state(self) -> None:
        second_spec = self._spec("other.service")
        self.supervisor.register(second_spec)
        second_runtime = self._runtime(second_spec)
        self.supervisor._runtime[second_spec.service_id] = second_runtime
        first_service = self._service()
        second_service = self._service(service_id=second_spec.service_id)

        self.supervisor._save_runtime_service(self.runtime, first_service)
        self.supervisor._save_runtime_service(second_runtime, second_service)

        self.assertEqual(len(self.store.saved), 2)
        self.assertIsNot(
            self.runtime.last_persisted_service,
            second_runtime.last_persisted_service,
        )
        self.assertIsNot(
            self.runtime.last_persisted_service.health.details,
            first_service.health.details,
        )
        self.assertIsNot(self.store.saved[0], self.runtime.last_persisted_service)

        first_service.health.details["ready"] = False
        self.assertTrue(self.runtime.last_persisted_service.health.details["ready"])
        self.assertTrue(self.store.saved[0].health.details["ready"])
        self.assertTrue(second_runtime.last_persisted_service.health.details["ready"])

    def test_adoption_force_saves_and_seeds_runtime_cache(self) -> None:
        existing = self._service()
        self.store.save_service(existing)
        self.store.saved.clear()
        self.supervisor._runtime.clear()
        with mock.patch(
            "pandrator_manager.supervisor.runtime.validate_identity",
            return_value=object(),
        ):
            self.supervisor._specs.clear()
            self.supervisor.register(self.spec)

        adopted = self.supervisor._runtime[self.spec.service_id]
        self.assertEqual(len(self.store.saved), 1)
        self.assertIsNotNone(adopted.last_persisted_service)
        self.assertIsNotNone(adopted.last_persisted_monotonic)
        self.assertEqual(
            adopted.last_persisted_service.process.manager_instance_id,
            "manager-test",
        )

    def _silence_probe(self, clock: _FakeClock, answers_from: float = float("inf")):
        def probe(spec: ManagedProcessSpec) -> HealthResult:
            if clock.now >= answers_from:
                return HealthResult(state=HealthState.HEALTHY, service_id=spec.service_id)
            return HealthResult(
                state=HealthState.UNHEALTHY,
                service_id=spec.service_id,
                message="timed out",
                details={"failure": "timeout"},
            )

        return probe

    @contextmanager
    def _supervised(self, clock: _FakeClock, probe, *, identity: object | None = None):
        identity = object() if identity is None else identity
        with (
            mock.patch(
                "pandrator_manager.supervisor.runtime.time.monotonic",
                side_effect=clock,
            ),
            mock.patch(
                "pandrator_manager.supervisor.runtime.validate_identity",
                return_value=identity,
            ),
            mock.patch(
                "pandrator_manager.supervisor.runtime.probe_health", side_effect=probe
            ) as probed,
            mock.patch.object(self.supervisor, "_terminate") as terminate,
            mock.patch.object(self.supervisor, "_start_one") as start,
            mock.patch.object(
                self.supervisor,
                "_schedule_restart",
                wraps=self.supervisor._schedule_restart,
            ) as scheduled,
        ):
            yield mock.Mock(probe=probed, terminate=terminate, start=start, scheduled=scheduled)

    def _tick(self, clock: _FakeClock, first: int, last: int) -> None:
        for second in range(first, last + 1):
            clock.now = float(second)
            self.supervisor.monitor_once()

    def test_service_silent_for_a_minute_is_degraded_and_not_restarted(self) -> None:
        clock = _FakeClock(100.0)
        with self._supervised(clock, self._silence_probe(clock, answers_from=161)) as calls:
            probe = calls.probe.side_effect
            calls.probe.side_effect = lambda spec: HealthResult(
                state=HealthState.HEALTHY, service_id=spec.service_id
            )
            self._tick(clock, 100, 100)
            calls.probe.side_effect = probe
            self._tick(clock, 101, 170)

        calls.scheduled.assert_not_called()
        self.assertEqual(
            [item.health.state for item in self.store.saved],
            [HealthState.HEALTHY, HealthState.DEGRADED, HealthState.HEALTHY],
        )
        degraded = self.store.saved[1].health
        self.assertEqual(degraded.message, "No answer yet; the process is running.")
        self.assertEqual(degraded.details["failure"], "timeout")
        since = datetime.fromisoformat(degraded.details["since"])
        self.assertEqual(since.utcoffset(), timedelta(0))

    def test_service_silent_for_two_minutes_is_restarted_once(self) -> None:
        clock = _FakeClock()
        with self._supervised(clock, self._silence_probe(clock)) as calls:
            self._tick(clock, 101, 220)
            calls.scheduled.assert_not_called()
            self._tick(clock, 221, 300)

        calls.scheduled.assert_called_once()
        calls.terminate.assert_called_once_with(self.runtime)
        self.assertEqual(calls.scheduled.call_args.kwargs["reason"], "No answer for 120 seconds.")

    def test_silence_counts_from_the_first_failed_probe_not_the_last_answer(self) -> None:
        clock = _FakeClock()
        with self._supervised(clock, self._silence_probe(clock, answers_from=0)) as calls:
            self._tick(clock, 100, 100)
            calls.probe.side_effect = self._silence_probe(clock)
            # Starting another service held the lock for ten minutes.
            self._tick(clock, 700, 819)
            calls.scheduled.assert_not_called()
            self._tick(clock, 820, 830)

        calls.scheduled.assert_called_once()

    def test_time_in_which_nobody_asked_does_not_count_as_silence(self) -> None:
        clock = _FakeClock()
        with self._supervised(clock, self._silence_probe(clock)) as calls:
            self._tick(clock, 101, 101)
            # Starting another service held the lock for five minutes, which
            # count as one gap of 15 seconds.
            self._tick(clock, 401, 505)
            calls.scheduled.assert_not_called()
            self._tick(clock, 506, 520)

        calls.scheduled.assert_called_once()

    def test_degraded_service_is_probed_every_five_seconds_and_snapshot_reuses_it(
        self,
    ) -> None:
        clock = _FakeClock()
        with self._supervised(clock, self._silence_probe(clock)) as calls:
            self._tick(clock, 101, 101)
            for _ in range(20):
                clock.now += 0.2
                snapshot = self.supervisor.snapshot()[0]
                self.supervisor.monitor_once()
            self.assertEqual(calls.probe.call_count, 1)
            self._tick(clock, 106, 106)
            self.assertEqual(calls.probe.call_count, 2)

        self.assertEqual(snapshot.health.state, HealthState.DEGRADED)
        self.assertIn("since", snapshot.health.details)
        self.assertEqual(len(self.store.saved), 1)

    def test_refused_and_wrong_answers_restart_after_three_failures_as_before(self) -> None:
        for failure in ("refused", "invalid"):
            with self.subTest(failure=failure):
                self.supervisor._pending.clear()
                self.supervisor._runtime[self.spec.service_id] = self._runtime(self.spec)
                clock = _FakeClock()
                answer = HealthResult(
                    state=HealthState.UNHEALTHY,
                    service_id=self.spec.service_id,
                    message="no",
                    details={"failure": failure},
                )
                with self._supervised(clock, lambda _spec, answer=answer: answer) as calls:
                    self._tick(clock, 101, 102)
                    calls.scheduled.assert_not_called()
                    self._tick(clock, 103, 103)
                calls.scheduled.assert_called_once()

    def test_exited_process_is_restarted_at_once(self) -> None:
        clock = _FakeClock()
        with (
            self._supervised(clock, self._silence_probe(clock)) as calls,
            mock.patch(
                "pandrator_manager.supervisor.runtime.validate_identity",
                return_value=None,
            ),
            mock.patch.object(self.supervisor, "_cleanup_owned_family"),
        ):
            self._tick(clock, 101, 101)
        calls.scheduled.assert_called_once()
        calls.probe.assert_not_called()

    def test_a_service_that_was_ended_is_not_shown_as_running(self) -> None:
        clock = _FakeClock()
        with self._supervised(clock, self._silence_probe(clock)) as calls:
            self._tick(clock, 101, 216)
            self.assertIsNotNone(self.store.saved[-1].process)
            calls.start.side_effect = AssertionError("not due yet")
            self._tick(clock, 221, 221)

        ended = self.store.saved[-1]
        self.assertIsNone(ended.process)
        self.assertTrue(ended.desired_running)
        self.assertEqual(ended.health.state, HealthState.UNHEALTHY)
        self.assertEqual(ended.health.message, "No answer for 120 seconds.")

    def test_a_service_restarts_although_its_end_could_not_be_saved(self) -> None:
        clock = _FakeClock()
        with self._supervised(clock, self._silence_probe(clock)) as calls:
            self._tick(clock, 101, 216)
            with (
                mock.patch.object(self.store, "save_service", side_effect=OSError("disk full")),
                self.assertRaises(OSError),
            ):
                self._tick(clock, 221, 221)
            calls.start.assert_not_called()
            self._tick(clock, 222, 222)
            calls.start.assert_called_once()

    @staticmethod
    def _refusal(spec: ManagedProcessSpec) -> HealthResult:
        return HealthResult(
            state=HealthState.UNHEALTHY,
            service_id=spec.service_id,
            message="refused",
            details={"failure": "refused"},
        )

    def test_one_refusal_after_several_timeouts_does_not_restart(self) -> None:
        clock = _FakeClock()
        silence = self._silence_probe(clock)
        with self._supervised(clock, silence) as calls:
            self._tick(clock, 101, 116)
            self.assertEqual(calls.probe.call_count, 4)
            calls.probe.side_effect = self._refusal
            self._tick(clock, 121, 121)
            calls.probe.side_effect = lambda spec: HealthResult(
                state=HealthState.HEALTHY, service_id=spec.service_id
            )
            self._tick(clock, 122, 122)

        calls.scheduled.assert_not_called()
        self.assertEqual(self.store.saved[-1].health.state, HealthState.HEALTHY)

    def test_three_refusals_after_several_timeouts_restart_once(self) -> None:
        clock = _FakeClock()
        with self._supervised(clock, self._silence_probe(clock)) as calls:
            self._tick(clock, 101, 116)
            calls.probe.side_effect = self._refusal
            self._tick(clock, 121, 122)
            calls.scheduled.assert_not_called()
            self._tick(clock, 123, 130)

        calls.scheduled.assert_called_once()

    def test_degraded_row_is_readable_by_the_unchanged_model(self) -> None:
        store = ManagerStore(Path(self.temporary.name) / "state.sqlite3")
        self.supervisor.store = store
        clock = _FakeClock()
        with self._supervised(clock, self._silence_probe(clock)):
            self._tick(clock, 101, 101)

        with store.transaction() as connection:
            raw = connection.execute("SELECT service_json FROM services").fetchone()[0]
        stored = ManagedService.model_validate_json(raw)
        self.assertEqual(stored.health.state, HealthState.DEGRADED)
        document = json.loads(raw)
        self.assertEqual(set(document), set(ManagedService.model_fields))
        self.assertEqual(set(document["health"]), set(HealthResult.model_fields))
        self.assertEqual(set(document["health"]["details"]), {"failure", "since"})

    def test_probe_names_the_kind_of_failure(self) -> None:
        http = self.spec.model_copy(
            update={"readiness": HealthProbeSpec(kind="http", url="http://127.0.0.1:1/health")}
        )
        cases = (
            (TimeoutError("timed out"), "timeout"),
            (URLError(TimeoutError("timed out")), "timeout"),
            (URLError(ConnectionRefusedError("refused")), "refused"),
            (ConnectionResetError("reset"), "refused"),
            (RemoteDisconnected("closed"), "refused"),
            (HTTPError("http://x", 503, "busy", None, None), "invalid"),
            (BadStatusLine("garbage"), "invalid"),
            (ValueError("wrong"), "invalid"),
        )
        for error, failure in cases:
            with self.subTest(error=error):
                with mock.patch(
                    "pandrator_manager.supervisor.health.local_urlopen", side_effect=error
                ):
                    result = probe_health(http)
                self.assertEqual(result.state, HealthState.UNHEALTHY)
                self.assertEqual(result.details["failure"], failure)

        tcp = self.spec.model_copy(update={"readiness": HealthProbeSpec(kind="tcp", port=1)})
        for error, failure in (
            (TimeoutError("timed out"), "timeout"),
            (ConnectionRefusedError("refused"), "refused"),
        ):
            with self.subTest(tcp=error):
                with mock.patch.object(socket, "create_connection", side_effect=error):
                    result = probe_health(tcp)
                self.assertEqual(result.details["failure"], failure)


if __name__ == "__main__":
    unittest.main()
