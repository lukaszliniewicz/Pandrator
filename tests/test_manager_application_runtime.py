import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from pandrator_manager import application_runtime as runtime_module
from pandrator_manager.application import create_application
from pandrator_manager.application_runtime import ApplicationRuntime
from pandrator_manager.errors import ManagerError
from pandrator_manager.models import (
    ComponentState,
    HealthResult,
    HealthState,
    ManagedProcessSpec,
    ManagedService,
    ProcessIdentity,
)
from pandrator_manager.network import (
    EndpointExposure,
    load_network_configuration,
)
from pandrator_manager.runtime_specs import (
    PANDRATOR_API_SERVICE,
    PANDRATOR_MCP_SERVICE,
    PANDRATOR_WORKER_SERVICE,
)


class _Supervisor:
    def __init__(self, running: set[str] | None = None, *, fail_start: Exception | None = None):
        self.specs: dict[str, ManagedProcessSpec] = {}
        self.running = set(running or ())
        self.fail_start = fail_start
        self.started: list[str] = []
        self.stopped: list[str] = []

    def snapshot(self, *, wait_seconds: float = -1) -> list[ManagedService]:
        del wait_seconds
        services = []
        for service_id, spec in self.specs.items():
            running = service_id in self.running
            services.append(
                ManagedService(
                    id=service_id,
                    component_id=spec.component_id,
                    service_key=service_id,
                    desired_running=running,
                    endpoint=(f"http://127.0.0.1:{spec.ports[0]}" if spec.ports else None),
                    port=spec.ports[0] if spec.ports else None,
                    process=(
                        ProcessIdentity(
                            pid=1234,
                            create_time=1.0,
                            executable=sys.executable,
                            manager_instance_id="runtime-test",
                        )
                        if running
                        else None
                    ),
                    health=HealthResult(
                        state=HealthState.HEALTHY if running else HealthState.STOPPED,
                        service_id=service_id,
                    ),
                )
            )
        return services

    def spec(self, service_id: str) -> ManagedProcessSpec | None:
        selected = self.specs.get(service_id)
        return selected.model_copy(deep=True) if selected is not None else None

    def replace_spec(self, spec: ManagedProcessSpec) -> ManagedProcessSpec | None:
        previous = self.specs.get(spec.service_id)
        self.specs[spec.service_id] = spec
        return previous

    def unregister(self, service_id: str) -> ManagedProcessSpec | None:
        return self.specs.pop(service_id, None)

    def start(self, service_id: str, *, cancellation=None, stoppable=True):
        if self.fail_start is not None:
            raise self.fail_start
        spec = self.specs[service_id]
        for dependency in spec.dependencies:
            self.start(dependency, cancellation=cancellation, stoppable=stoppable)
        self.started.append(service_id)
        self.running.add(service_id)
        return self.snapshot()[0]

    def stop(self, service_id: str) -> ManagedService:
        self.stopped.append(service_id)
        self.running.discard(service_id)
        return ManagedService(
            id=service_id,
            component_id="pandrator",
            service_key=service_id,
        )


def _specs(_layout, *, exposure: EndpointExposure, **_kwargs) -> tuple[ManagedProcessSpec, ...]:
    return (
        ManagedProcessSpec(
            service_id=PANDRATOR_API_SERVICE,
            component_id="pandrator",
            label=PANDRATOR_API_SERVICE,
            executable=sys.executable,
            ports=(exposure.port,),
        ),
        ManagedProcessSpec(
            service_id=PANDRATOR_WORKER_SERVICE,
            component_id="pandrator",
            label=PANDRATOR_WORKER_SERVICE,
            executable=sys.executable,
            dependencies=(PANDRATOR_API_SERVICE,),
            ports=(exposure.port,),
        ),
    )


class ApplicationRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.application = create_application(self.temporary.name)
        self.application.instance_id = "runtime-test"
        self.layout = self.application.context.layout
        self.installed = mock.patch.object(
            self.application,
            "inspect_component",
            return_value=SimpleNamespace(state=ComponentState.PRESENT),
        )
        self.installed.start()
        self.addCleanup(self.installed.stop)
        self.patched_specs = mock.patch.object(
            runtime_module,
            "pandrator_runtime_specs",
            side_effect=_specs,
        )
        self.patched_specs.start()
        self.addCleanup(self.patched_specs.stop)

    def _runtime(self, supervisor, *, port=18097) -> ApplicationRuntime:
        return ApplicationRuntime(
            self.application,
            supervisor,
            client_secret="test-secret",
            manager_exposure=EndpointExposure(port=0),
            exposure=EndpointExposure(port=port),
            shutdown_event=threading.Event(),
        )

    def _running_supervisor(self) -> _Supervisor:
        supervisor = _Supervisor(running={PANDRATOR_API_SERVICE, PANDRATOR_WORKER_SERVICE})
        for spec in _specs(self.layout, exposure=EndpointExposure(port=18097)):
            supervisor.replace_spec(spec)
        return supervisor

    def test_start_runs_without_http_and_reports_the_application(self):
        supervisor = _Supervisor()
        runtime = self._runtime(supervisor)

        result = runtime.start()

        self.assertTrue(result["installed"])
        self.assertTrue(result["running"])
        self.assertTrue(result["healthy"])
        self.assertEqual(result["browser_url"], "http://127.0.0.1:18097")
        self.assertEqual(
            supervisor.started,
            [PANDRATOR_API_SERVICE, PANDRATOR_WORKER_SERVICE],
        )
        self.assertEqual(
            set(supervisor.specs),
            {PANDRATOR_API_SERVICE, PANDRATOR_WORKER_SERVICE},
        )

    def test_an_assistant_server_stopped_meanwhile_does_not_start_after_all(self):
        supervisor = self._running_supervisor()
        supervisor.specs[PANDRATOR_MCP_SERVICE] = supervisor.specs[
            PANDRATOR_API_SERVICE
        ].model_copy(update={"service_id": PANDRATOR_MCP_SERVICE})
        runtime = self._runtime(supervisor)
        for stopped in (True, False):
            with runtime.exclusive:
                asked = runtime._mcp_asked = object()
                runtime._start_mcp_afterwards(asked)
                if stopped:
                    runtime.leave_mcp_stopped()
            for thread in threading.enumerate():
                if thread.name == "pandrator-manager-mcp-start":
                    thread.join(30)
            self.assertIs(PANDRATOR_MCP_SERVICE not in supervisor.running, stopped)

    def test_the_assistant_server_waits_for_a_change_of_an_installation(self):
        supervisor = self._running_supervisor()
        supervisor.specs[PANDRATOR_MCP_SERVICE] = supervisor.specs[
            PANDRATOR_API_SERVICE
        ].model_copy(update={"service_id": PANDRATOR_MCP_SERVICE})
        runtime = self._runtime(supervisor)
        asked_again = threading.Event()
        changing = [mock.Mock(id="operation-1"), mock.Mock(id="operation-1"), None]

        def operation(store):
            self.assertIs(store, self.application.store)
            if len(changing) == 1:
                asked_again.set()
            return changing.pop(0)

        with (
            mock.patch.object(runtime_module, "operation_that_changes", operation),
            mock.patch.object(runtime_module, "MCP_RETRY_SECONDS", 0.01),
        ):
            runtime._mcp_asked = asked = object()
            runtime._start_mcp_afterwards(asked)
            self.assertTrue(asked_again.wait(30))
            for thread in threading.enumerate():
                if thread.name == "pandrator-manager-mcp-start":
                    thread.join(30)
        self.assertIn(PANDRATOR_MCP_SERVICE, supervisor.running)

    def test_opening_does_not_wait_for_the_assistant_server(self):
        release = threading.Event()
        self.addCleanup(release.set)
        supervisor = _Supervisor()
        start = supervisor.start

        def start_slowly(service_id, **options):
            if service_id == PANDRATOR_MCP_SERVICE:
                self.assertTrue(release.wait(30))
            return start(service_id, **options)

        supervisor.start = start_slowly

        def specs(layout, **options):
            api, worker = _specs(layout, **options)
            mcp = api.model_copy(update={"service_id": PANDRATOR_MCP_SERVICE})
            return api, worker, mcp

        runtime = self._runtime(supervisor)
        with (
            mock.patch.object(runtime_module, "pandrator_runtime_specs", side_effect=specs),
            mock.patch.object(runtime_module.requests, "Session") as session,
        ):
            answer = session.return_value.__enter__.return_value.post.return_value
            answer.status_code = 200
            answer.json.return_value = {"token": "sign-in"}
            opened: list[str] = []
            opening = threading.Thread(target=lambda: opened.append(runtime.launch_url()))
            opening.start()
            opening.join(20)
            self.assertFalse(opening.is_alive(), "Opening waited for the assistant server.")
            self.assertEqual(["http://127.0.0.1:18097/#bootstrap=sign-in"], opened)
            self.assertNotIn(PANDRATOR_MCP_SERVICE, supervisor.running)
            release.set()
            for thread in threading.enumerate():
                if thread.name == "pandrator-manager-mcp-start":
                    thread.join(30)
        self.assertIn(PANDRATOR_MCP_SERVICE, supervisor.running)

    def test_an_assistant_server_stopped_while_pandrator_opens_stays_stopped(self):
        supervisor = _Supervisor()

        def specs(layout, **options):
            api, worker = _specs(layout, **options)
            return api, worker, api.model_copy(update={"service_id": PANDRATOR_MCP_SERVICE})

        runtime = self._runtime(supervisor)

        def stopped_meanwhile(_current):
            runtime.leave_mcp_stopped()
            return "http://127.0.0.1:18097/"

        with (
            mock.patch.object(runtime_module, "pandrator_runtime_specs", side_effect=specs),
            mock.patch.object(runtime, "_browser_url", side_effect=stopped_meanwhile),
        ):
            runtime.launch_url()
            for thread in threading.enumerate():
                if thread.name == "pandrator-manager-mcp-start":
                    thread.join(30)
        self.assertIn(PANDRATOR_WORKER_SERVICE, supervisor.running)
        self.assertNotIn(PANDRATOR_MCP_SERVICE, supervisor.running)

    def test_what_runs_can_be_opened_beside_an_installation(self):
        runtime = self._runtime(self._running_supervisor())
        with (
            mock.patch.object(
                self.application.store, "list_operations", return_value=[mock.Mock()]
            ),
            mock.patch.object(runtime_module.requests, "Session") as session,
        ):
            answer = session.return_value.__enter__.return_value.post.return_value
            answer.status_code = 200
            answer.json.return_value = {"token": "sign-in"}
            self.assertEqual("http://127.0.0.1:18097/#bootstrap=sign-in", runtime.launch_url())
            stopped = self._runtime(_Supervisor())
            with self.assertRaises(ManagerError) as refused:
                stopped.launch_url()
        self.assertEqual("maintenance_in_progress", refused.exception.code)

    def test_failed_start_reports_a_clear_error(self):
        supervisor = _Supervisor(fail_start=RuntimeError("port is taken"))
        runtime = self._runtime(supervisor)

        with self.assertRaises(ManagerError) as raised:
            runtime.start()

        self.assertEqual(raised.exception.code, "application_start_failed")
        self.assertEqual(raised.exception.http_status, 409)
        self.assertIn("port is taken", raised.exception.message)

    def test_recordings_pause_before_every_way_to_end_pandrator(self):
        ways = {
            "stop": (lambda runtime: runtime.stop(), False),
            "restart": (lambda runtime: runtime.restart(), True),
            "network": (
                lambda runtime: runtime.update_network(
                    EndpointExposure(port=18098),
                    restart_if_running=True,
                    secure_transport=False,
                    remote_addr="127.0.0.1",
                ),
                True,
            ),
        }
        for name, (end, goes_on) in ways.items():
            with self.subTest(name):
                supervisor = self._running_supervisor()
                runtime = self._runtime(supervisor)
                asked = []

                def ask(_endpoint, path="", body=None, *, asked=asked, supervisor=supervisor):
                    asked.append((path, (body or {}).get("goes_on"), list(supervisor.stopped)))
                    return []

                with mock.patch.object(runtime.work, "_ask", ask):
                    end(runtime)
                self.assertEqual(("/pause", goes_on, []), asked[0])
                self.assertTrue(supervisor.stopped)

    def test_network_change_restarts_services_without_http(self):
        supervisor = self._running_supervisor()
        runtime = self._runtime(supervisor)

        result = runtime.update_network(
            EndpointExposure(port=18098),
            restart_if_running=True,
            secure_transport=False,
            remote_addr="127.0.0.1",
        )

        self.assertEqual(result["application"]["port"], 18098)
        self.assertEqual(
            set(supervisor.stopped),
            {PANDRATOR_API_SERVICE, PANDRATOR_WORKER_SERVICE},
        )
        self.assertEqual(
            set(supervisor.started),
            {PANDRATOR_API_SERVICE, PANDRATOR_WORKER_SERVICE},
        )
        self.assertEqual(supervisor.specs[PANDRATOR_API_SERVICE].ports, (18098,))
        self.assertEqual(runtime.exposure.port, 18098)
        self.assertEqual(
            supervisor.running,
            {PANDRATOR_API_SERVICE, PANDRATOR_WORKER_SERVICE},
        )
        saved = load_network_configuration(self.layout)
        self.assertEqual(saved.application.port, 18098)

    def test_failed_network_change_restores_exposure_and_services(self):
        supervisor = self._running_supervisor()
        runtime = self._runtime(supervisor)
        real_save = runtime_module.save_network_configuration
        attempts = []

        def fail_once(*args, **kwargs):
            attempts.append(args)
            if len(attempts) == 1:
                raise OSError("disk full")
            return real_save(*args, **kwargs)

        with mock.patch.object(
            runtime_module,
            "save_network_configuration",
            side_effect=fail_once,
        ):
            with self.assertRaises(ManagerError) as raised:
                runtime.update_network(
                    EndpointExposure(port=18098),
                    restart_if_running=True,
                    secure_transport=False,
                    remote_addr="127.0.0.1",
                )

        self.assertEqual(raised.exception.http_status, 500)
        self.assertEqual(runtime.exposure.port, 18097)
        self.assertEqual(
            set(supervisor.stopped),
            {PANDRATOR_API_SERVICE, PANDRATOR_WORKER_SERVICE},
        )
        self.assertEqual(
            set(supervisor.started),
            {PANDRATOR_API_SERVICE, PANDRATOR_WORKER_SERVICE},
        )
        self.assertEqual(supervisor.specs[PANDRATOR_API_SERVICE].ports, (18097,))
        self.assertEqual(
            supervisor.running,
            {PANDRATOR_API_SERVICE, PANDRATOR_WORKER_SERVICE},
        )
        self.assertEqual(len(attempts), 2)


if __name__ == "__main__":
    unittest.main()
