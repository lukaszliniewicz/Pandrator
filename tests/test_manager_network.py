import http.client
import os
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from pandrator.runtime import DataPaths
from pandrator.web.capabilities import crispasr_install_preferences
from pandrator.web.cli import command_serve, serve_network_profile
from pandrator_manager import application_runtime as runtime_module
from pandrator_manager.api import create_api
from pandrator_manager.application import create_application
from pandrator_manager.context import WorkspaceLayout
from pandrator_manager.daemon import create_manager_server, keep_loopback_proxy_headers
from pandrator_manager.models import (
    HealthProbeSpec,
    HealthState,
    ManagedService,
    ProcessIdentity,
)
from pandrator_manager.network import (
    AccessMode,
    EndpointExposure,
    NetworkConfiguration,
    load_network_configuration,
    save_network_configuration,
)
from pandrator_manager.runtime_specs import (
    PANDRATOR_API_SERVICE,
    PANDRATOR_MCP_SERVICE,
    PANDRATOR_WORKER_SERVICE,
    PANDRATOR_WORKER_SERVICES,
    pandrator_runtime_specs,
)
from pandrator_manager.supervisor import ProcessSupervisor
from pandrator_manager.supervisor.health import probe_health


class NetworkConfigurationTests(unittest.TestCase):
    def test_loopback_is_the_default_and_remote_profiles_fail_closed(self):
        local = NetworkConfiguration()
        self.assertEqual(AccessMode.LOCAL, local.manager.mode)
        self.assertFalse(local.manager.remote_enabled)
        self.assertEqual("http://127.0.0.1:8097", local.application.browser_base_url)

        with self.assertRaisesRegex(ValueError, "public URL"):
            EndpointExposure(
                mode=AccessMode.PRIVATE_NETWORK,
                bind_host="0.0.0.0",
                port=8098,
                allow_insecure_remote=True,
            )
        with self.assertRaisesRegex(ValueError, "explicit"):
            EndpointExposure(
                mode=AccessMode.PRIVATE_NETWORK,
                bind_host="0.0.0.0",
                port=8098,
                public_url="http://gpu-box.local:8098",
            )
        with self.assertRaisesRegex(ValueError, "proxy hops"):
            EndpointExposure(
                mode=AccessMode.HTTPS_PROXY,
                bind_host="0.0.0.0",
                port=8098,
                public_url="https://gpu.example",
            )
        with self.assertRaisesRegex(ValueError, "must match"):
            EndpointExposure(
                mode=AccessMode.PRIVATE_NETWORK,
                bind_host="0.0.0.0",
                port=8098,
                public_url="http://gpu-box.local:8097",
                allow_insecure_remote=True,
            )

    def test_environment_profile_can_be_persisted_without_owner_password(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = WorkspaceLayout.from_value(directory)
            layout.ensure_base_directories()
            environment = {
                "PANDRATOR_MANAGER_MODE": "private_network",
                "PANDRATOR_MANAGER_BIND_HOST": "0.0.0.0",
                "PANDRATOR_MANAGER_PORT": "8098",
                "PANDRATOR_MANAGER_PUBLIC_URL": "http://gpu-box.local:8098",
                "PANDRATOR_MANAGER_ALLOW_INSECURE_REMOTE": "true",
                "PANDRATOR_MODE": "https_proxy",
                "PANDRATOR_BIND_HOST": "0.0.0.0",
                "PANDRATOR_PORT": "8097",
                "PANDRATOR_PUBLIC_URL": "https://pandrator.example",
                "PANDRATOR_PROXY_HOPS": "1",
                "PANDRATOR_OWNER_PASSWORD": "must-not-be-persisted",
            }
            configured = load_network_configuration(
                layout,
                environment=environment,
            )
            save_network_configuration(layout, configured)
            payload = layout.network_configuration.read_text(encoding="utf-8")
            reloaded = load_network_configuration(layout, environment={})

        self.assertNotIn("must-not-be-persisted", payload)
        self.assertEqual("http://gpu-box.local:8098", reloaded.manager.public_url)
        self.assertEqual("https://pandrator.example", reloaded.application.public_url)
        self.assertTrue(reloaded.application.secure_cookies)

    def test_runtime_spec_uses_internal_probe_and_external_browser_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = WorkspaceLayout.from_value(directory)
            layout.ensure_base_directories()
            crispasr = Path(directory) / "crispasr"
            crispasr.mkdir()
            crispasr_executable = crispasr / (
                "crispasr.exe" if os.name == "nt" else "crispasr"
            )
            crispasr_executable.write_bytes(b"fixture")
            exposure = EndpointExposure(
                mode=AccessMode.HTTPS_PROXY,
                bind_host="0.0.0.0",
                port=8097,
                public_url="https://pandrator.example",
                trusted_hosts=("alias.example",),
                proxy_hops=1,
            )
            with mock.patch(
                "pandrator_manager.runtime_specs.active_component_path",
                side_effect=lambda _layout, component_id: (
                    crispasr if component_id == "crispasr" else None
                ),
            ):
                api, mcp, worker = pandrator_runtime_specs(
                    layout,
                    exposure=exposure,
                    preferences={
                        "CRISPASR_DEFAULT_ENGINE": "moss",
                        "PANDRATOR_OWNER_PASSWORD": "one-time-owner-password",
                    },
                )

        self.assertIn("--public-url", api.arguments)
        self.assertIn("https://pandrator.example", api.arguments)
        self.assertIn("--proxy-hops", api.arguments)
        self.assertIn("pandrator.example", api.arguments)
        self.assertEqual(
            "http://127.0.0.1:8097/api/v1/health",
            api.readiness.url,
        )
        self.assertEqual("pandrator.mcp", mcp.service_id)
        self.assertEqual("http://127.0.0.1:8099/health", mcp.readiness.url)
        self.assertEqual(("pandrator.worker",), mcp.dependencies)
        self.assertIn(str(layout.mcp_credential), mcp.arguments)
        self.assertIn(str(layout.mcp_configuration), mcp.arguments)
        self.assertEqual("moss", api.environment["CRISPASR_DEFAULT_ENGINE"])
        self.assertEqual(
            str(crispasr_executable),
            worker.environment["CRISPASR_EXECUTABLE"],
        )
        self.assertNotIn("PANDRATOR_OWNER_PASSWORD", worker.environment)

    def test_legacy_source_without_public_url_option_remains_launchable(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = WorkspaceLayout.from_value(directory)
            legacy = layout.root / "Pandrator"
            cli = legacy / "pandrator" / "web" / "cli.py"
            cli.parent.mkdir(parents=True)
            cli.write_text(
                'serve.add_argument("--trusted-host")\n'
                'serve.add_argument("--allow-insecure-remote")\n',
                encoding="utf-8",
            )
            exposure = EndpointExposure(
                mode=AccessMode.PRIVATE_NETWORK,
                bind_host="0.0.0.0",
                port=8097,
                public_url="http://192.168.1.164:8097",
                trusted_hosts=("192.168.1.164",),
                allow_insecure_remote=True,
            )

            api, _worker = pandrator_runtime_specs(
                layout,
                exposure=exposure,
            )

        self.assertNotIn("--public-url", api.arguments)
        self.assertIn("--trusted-host", api.arguments)
        self.assertIn("--allow-insecure-remote", api.arguments)
        self.assertIsNone(api.readiness.expected_service)
        self.assertIsNone(api.readiness.expected_protocol)
        self.assertEqual({"status": "ok"}, api.readiness.expected_json)

    def test_crispasr_manager_preferences_override_legacy_config(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = DataPaths.from_value(directory)
            Path(directory, "config.json").write_text(
                '{"crispasr_engine":"whisper-large-v3",'
                '"crispasr_model_quantization":"f16"}',
                encoding="utf-8",
            )
            previous_engine = os.environ.get("CRISPASR_DEFAULT_ENGINE")
            previous_quantization = os.environ.get(
                "CRISPASR_DEFAULT_QUANTIZATION"
            )
            try:
                os.environ["CRISPASR_DEFAULT_ENGINE"] = "moss"
                os.environ["CRISPASR_DEFAULT_QUANTIZATION"] = "q4"
                preferences = crispasr_install_preferences(paths)
            finally:
                if previous_engine is None:
                    os.environ.pop("CRISPASR_DEFAULT_ENGINE", None)
                else:
                    os.environ["CRISPASR_DEFAULT_ENGINE"] = previous_engine
                if previous_quantization is None:
                    os.environ.pop("CRISPASR_DEFAULT_QUANTIZATION", None)
                else:
                    os.environ[
                        "CRISPASR_DEFAULT_QUANTIZATION"
                    ] = previous_quantization

        self.assertEqual("moss", preferences["engine"])
        self.assertEqual("q4_k", preferences["quantization"])


class RemoteRecoveryBoundaryTests(unittest.TestCase):
    def _api(self, directory, exposure):
        application = create_application(directory)
        application.instance_id = "network-test"
        supervisor = ProcessSupervisor(
            application.context,
            application.store,
            manager_instance_id="network-test",
        )
        return create_api(
            application,
            supervisor,
            client_secret="n" * 43,
            manager_exposure=exposure,
        )

    def test_private_network_recovery_uses_public_url_and_exact_hosts(self):
        exposure = EndpointExposure(
            mode=AccessMode.PRIVATE_NETWORK,
            bind_host="0.0.0.0",
            port=8098,
            public_url="http://gpu-box.local:8098",
            allow_insecure_remote=True,
        )
        with tempfile.TemporaryDirectory() as directory:
            client = self._api(directory, exposure).test_client()
            remote = {"REMOTE_ADDR": "192.0.2.44"}
            self.assertEqual(
                200,
                client.get(
                    "/v1/health",
                    headers={"Host": "gpu-box.local:8098"},
                    environ_overrides=remote,
                ).status_code,
            )
            self.assertEqual(
                400,
                client.get(
                    "/v1/health",
                    headers={"Host": "attacker.example"},
                    environ_overrides=remote,
                ).status_code,
            )
            self.assertEqual(
                403,
                client.get(
                    "/v1/health",
                    headers={
                        "Host": "gpu-box.local:8098",
                        "Origin": "http://attacker.example",
                    },
                    environ_overrides=remote,
                ).status_code,
            )
            self.assertEqual(
                403,
                client.get(
                    "/v1/health",
                    headers={
                        "Host": "gpu-box.local:8098",
                        "Origin": "http://gpu-box.local:invalid",
                    },
                    environ_overrides=remote,
                ).status_code,
            )
            response = client.post(
                "/v1/recovery-sessions",
                headers={
                    "Host": "gpu-box.local:8098",
                    "Authorization": f"Bearer {'n' * 43}",
                    "Idempotency-Key": "remote-recovery",
                },
                json={},
                environ_overrides={"REMOTE_ADDR": "127.0.0.1"},
            )

        self.assertEqual(200, response.status_code)
        self.assertTrue(
            response.get_json()["url"].startswith(
                "http://gpu-box.local:8098/recovery#token="
            )
        )

    def test_https_proxy_sets_secure_cookie_and_rejects_spoofed_origin(self):
        exposure = EndpointExposure(
            mode=AccessMode.HTTPS_PROXY,
            bind_host="127.0.0.1",
            port=8098,
            public_url="https://setup.example",
            proxy_hops=1,
        )
        forwarded = {
            "Host": "127.0.0.1:8098",
            "X-Forwarded-For": "198.51.100.25",
            "X-Forwarded-Host": "setup.example",
            "X-Forwarded-Port": "443",
            "X-Forwarded-Proto": "https",
        }
        with tempfile.TemporaryDirectory() as directory:
            client = self._api(directory, exposure).test_client()
            issued = client.post(
                "/v1/recovery-sessions",
                headers={
                    "Host": "setup.example",
                    "Authorization": f"Bearer {'n' * 43}",
                    "Idempotency-Key": "https-recovery",
                },
                json={},
                environ_overrides={"REMOTE_ADDR": "127.0.0.1"},
            )
            token = parse_qs(
                urlsplit(issued.get_json()["url"]).fragment
            )["token"][0]
            exchanged = client.post(
                "/v1/recovery/exchange",
                headers=forwarded,
                json={"token": token},
                environ_overrides={"REMOTE_ADDR": "127.0.0.1"},
            )

        self.assertEqual(200, issued.status_code)
        self.assertEqual(200, exchanged.status_code)
        self.assertIn("Secure", exchanged.headers["Set-Cookie"])
        self.assertIn("Max-Age=", exchanged.headers["Set-Cookie"])
        self.assertEqual(
            "max-age=31536000",
            exchanged.headers["Strict-Transport-Security"],
        )

    def test_private_http_browser_can_choose_session_only_or_remembered_cookie(self):
        exposure = EndpointExposure(
            mode=AccessMode.PRIVATE_NETWORK,
            bind_host="0.0.0.0",
            port=8098,
            public_url="http://gpu-box.local:8098",
            allow_insecure_remote=True,
        )
        headers = {
            "Host": "gpu-box.local:8098",
            "Origin": "http://gpu-box.local:8098",
        }
        remote = {"REMOTE_ADDR": "192.0.2.44"}
        with tempfile.TemporaryDirectory() as directory:
            client = self._api(directory, exposure).test_client()

            def exchange(key, remember):
                issued = client.post(
                    "/v1/recovery-sessions",
                    headers={
                        "Host": "gpu-box.local:8098",
                        "Authorization": f"Bearer {'n' * 43}",
                        "Idempotency-Key": key,
                    },
                    json={},
                    environ_overrides={
                        "REMOTE_ADDR": "127.0.0.1"
                    },
                )
                token = parse_qs(
                    urlsplit(issued.get_json()["url"]).fragment
                )["token"][0]
                return client.post(
                    "/v1/recovery/exchange",
                    headers=headers,
                    json={"token": token, "remember": remember},
                    environ_overrides=remote,
                )

            transient = exchange("private-transient", False)
            remembered = exchange("private-remembered", True)

        self.assertEqual(200, transient.status_code)
        self.assertFalse(transient.get_json()["session"]["remembered"])
        self.assertNotIn("Max-Age=", transient.headers["Set-Cookie"])
        self.assertNotIn("Secure", transient.headers["Set-Cookie"])
        self.assertEqual(200, remembered.status_code)
        self.assertTrue(remembered.get_json()["session"]["remembered"])
        self.assertIn("Max-Age=", remembered.headers["Set-Cookie"])
        self.assertTrue(
            remembered.get_json()["policy"]["insecure_private_http"]
        )
        self.assertEqual(
            7 * 24 * 60 * 60,
            remembered.get_json()["policy"]["remembered_idle_ttl_seconds"],
        )

    def test_local_application_profile_can_be_saved_before_install(self):
        with tempfile.TemporaryDirectory() as directory:
            client = self._api(
                directory,
                EndpointExposure(port=0),
            ).test_client()
            access = {
                "exposure": {
                    "mode": "local",
                    "bind_host": "127.0.0.1",
                    "port": 18197,
                    "public_url": None,
                    "trusted_hosts": [],
                    "proxy_hops": 0,
                    "allow_insecure_remote": False,
                }
            }
            response = client.put(
                "/v1/network/application",
                headers={
                    "Authorization": f"Bearer {'n' * 43}",
                    "Idempotency-Key": "local-before-install",
                },
                json=access,
            )
            persisted = load_network_configuration(
                WorkspaceLayout.from_value(directory),
                environment={},
            )
            # The same access again is no reason to write, or to restart Pandrator.
            with mock.patch.object(runtime_module, "save_network_configuration") as saved:
                again = client.put(
                    "/v1/network/application",
                    headers={
                        "Authorization": f"Bearer {'n' * 43}",
                        "Idempotency-Key": "local-again",
                    },
                    json=access,
                )
            saved.assert_not_called()

        self.assertEqual(200, response.status_code, response.get_json())
        self.assertEqual(200, again.status_code, again.get_json())
        self.assertEqual(18197, persisted.application.port)


_PANDRATOR_SERVICES = (
    PANDRATOR_API_SERVICE,
    *PANDRATOR_WORKER_SERVICES,
    PANDRATOR_MCP_SERVICE,
)
_PROCESS = ProcessIdentity(
    pid=4242,
    create_time=1.0,
    executable="/usr/bin/python3",
    manager_instance_id="network-test",
)


class _FakeSupervisor:
    """Stands in for the supervisor and records what a network change does."""

    def __init__(self, running):
        self.running = set(running)
        self.calls = []

    def spec(self, service_id):
        return object() if service_id in _PANDRATOR_SERVICES else None

    def unregister(self, service_id):
        self.calls.append(("unregister", service_id))

    def replace_spec(self, specification):
        self.calls.append(("replace_spec", specification.service_id))

    def snapshot(self, *, wait_seconds=-1):
        return [
            ManagedService(
                id=service_id,
                component_id="pandrator",
                service_key=service_id,
                process=_PROCESS if service_id in self.running else None,
            )
            for service_id in _PANDRATOR_SERVICES
        ]

    def stop(self, service_id):
        self.calls.append(("stop", service_id))
        self.running.discard(service_id)

    def start(self, service_id, cancellation=None, stoppable=True):
        self.calls.append(("start", service_id))
        self.running.add(service_id)


class NetworkChangeRestartsRunningServicesTests(unittest.TestCase):
    """A network change counts every running Pandrator service, and restores them."""

    secret = "n" * 43

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.application = create_application(directory.name)
        self.application.instance_id = "network-test"
        installed = [{"definition": {"id": "pandrator"}, "inspection": {"state": "present"}}]
        for patcher in (
            mock.patch.object(self.application, "list_components", return_value=installed),
            mock.patch.object(runtime_module, "pandrator_runtime_specs", return_value=()),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _change(self, running):
        self.supervisor = _FakeSupervisor(running)
        api = create_api(
            self.application,
            self.supervisor,
            client_secret=self.secret,
            manager_exposure=EndpointExposure(port=0),
        )
        return api.test_client().put(
            "/v1/network/application",
            headers={
                "Authorization": f"Bearer {self.secret}",
                "Idempotency-Key": "network-change",
            },
            json={
                "exposure": {
                    "mode": "local",
                    "bind_host": "127.0.0.1",
                    "port": 18197,
                    "public_url": None,
                    "trusted_hosts": [],
                    "proxy_hops": 0,
                    "allow_insecure_remote": False,
                },
                "restart_if_running": True,
            },
        )

    def test_api_running_without_a_worker_is_stopped_and_started_again(self):
        response = self._change({PANDRATOR_API_SERVICE})

        self.assertEqual(200, response.status_code, response.get_json())
        self.assertIn(("stop", PANDRATOR_API_SERVICE), self.supervisor.calls)
        self.assertIn(("start", PANDRATOR_API_SERVICE), self.supervisor.calls)
        # A worker that was stopped on purpose stays stopped.
        self.assertFalse(
            any(
                call[0] == "start" and call[1] in PANDRATOR_WORKER_SERVICES
                for call in self.supervisor.calls
            )
        )
        self.assertEqual({PANDRATOR_API_SERVICE}, self.supervisor.running)

    def test_an_mcp_that_does_not_start_again_undoes_the_change(self):
        running = {PANDRATOR_API_SERVICE, *PANDRATOR_WORKER_SERVICES, PANDRATOR_MCP_SERVICE}
        real_start = _FakeSupervisor.start
        failures = [RuntimeError("the port is taken")]

        def start(supervisor, service_id, cancellation=None, stoppable=True):
            if service_id == PANDRATOR_MCP_SERVICE and failures:
                raise failures.pop()
            real_start(
                supervisor, service_id, cancellation, stoppable=stoppable
            )

        with mock.patch.object(_FakeSupervisor, "start", start):
            response = self._change(running)

        self.assertEqual(409, response.status_code)
        self.assertIn("the port is taken", response.get_data(as_text=True))
        self.assertEqual(running, self.supervisor.running)

    def test_a_change_that_cannot_be_undone_says_what_is_reachable(self):
        running = {PANDRATOR_API_SERVICE, *PANDRATOR_WORKER_SERVICES}
        real_start, real_stop = _FakeSupervisor.start, _FakeSupervisor.stop

        def start(supervisor, service_id, cancellation=None, stoppable=True):
            if service_id in PANDRATOR_WORKER_SERVICES:
                raise RuntimeError("the worker ended")
            real_start(
                supervisor, service_id, cancellation, stoppable=stoppable
            )

        def stop(supervisor, service_id):
            if ("start", PANDRATOR_API_SERVICE) in supervisor.calls:
                raise RuntimeError("it does not end")
            real_stop(supervisor, service_id)

        with (
            mock.patch.object(_FakeSupervisor, "start", start),
            mock.patch.object(_FakeSupervisor, "stop", stop),
        ):
            response = self._change(running)

        self.assertEqual(409, response.status_code)
        self.assertEqual(
            "network_change_incomplete", response.get_json()["error"]["code"]
        )
        self.assertEqual({PANDRATOR_API_SERVICE}, self.supervisor.running)
        # The settings name the address it listens on.
        saved = load_network_configuration(self.application.context.layout)
        self.assertEqual(18197, saved.application.port)

    def test_a_worker_that_does_not_end_does_not_keep_the_new_address(self):
        worker = PANDRATOR_WORKER_SERVICES[0]
        running = {PANDRATOR_API_SERVICE, worker, PANDRATOR_MCP_SERVICE}
        real_start, real_stop = _FakeSupervisor.start, _FakeSupervisor.stop
        failures = [RuntimeError("the port is taken")]
        given, addresses = [], []

        def specs(_layout, *, exposure, preferences):
            return [
                SimpleNamespace(
                    service_id=service_id, executable=__file__, port=exposure.port
                )
                for service_id in _PANDRATOR_SERVICES
            ]

        def start(supervisor, service_id, cancellation=None, stoppable=True):
            if service_id == PANDRATOR_MCP_SERVICE and failures:
                raise failures.pop()
            if service_id == PANDRATOR_API_SERVICE:
                addresses.append(given[-1])
            real_start(
                supervisor, service_id, cancellation, stoppable=stoppable
            )

        def stop(supervisor, service_id):
            if service_id == worker and ("start", worker) in supervisor.calls:
                raise RuntimeError("it does not end")
            real_stop(supervisor, service_id)

        def replace_spec(supervisor, specification):
            self.assertNotIn(specification.service_id, supervisor.running)
            if specification.service_id == PANDRATOR_API_SERVICE:
                given.append(specification.port)

        with (
            mock.patch.object(runtime_module, "pandrator_runtime_specs", specs),
            mock.patch.object(_FakeSupervisor, "start", start),
            mock.patch.object(_FakeSupervisor, "stop", stop),
            mock.patch.object(_FakeSupervisor, "replace_spec", replace_spec),
        ):
            response = self._change(running)

        self.assertEqual(409, response.status_code)
        saved = load_network_configuration(self.application.context.layout)
        self.assertNotEqual(18197, saved.application.port)
        self.assertEqual([18197, saved.application.port], addresses)
        self.assertEqual(running, self.supervisor.running)

    def test_failed_change_starts_again_what_was_running_on_the_old_access(self):
        real_save = runtime_module.save_network_configuration
        attempts = []

        def fail_once(*args, **kwargs):
            attempts.append(args)
            if len(attempts) == 1:
                raise OSError("disk full")
            return real_save(*args, **kwargs)

        running = {PANDRATOR_API_SERVICE, *PANDRATOR_WORKER_SERVICES}
        with mock.patch.object(runtime_module, "save_network_configuration", side_effect=fail_once):
            response = self._change(running)

        self.assertEqual(500, response.status_code)
        self.assertEqual(running, self.supervisor.running)
        self.assertEqual(2, len(attempts))


def wait_for_the_opened_app(gate, **kwargs):
    """Listen as the real server does, then wait for the prepared app."""

    listening = kwargs.get("on_listening")
    if listening is not None:
        listening()
    deadline = time.monotonic() + 60
    while gate.app is None and time.monotonic() < deadline:
        time.sleep(0.01)
    return gate.app


class PandratorServeNetworkTests(unittest.TestCase):
    @staticmethod
    def _args(**overrides):
        values = {
            "host": "127.0.0.1",
            "port": 8097,
            "threads": 6,
            "trusted_host": [],
            "proxy_hops": 0,
            "public_url": None,
            "allow_insecure_remote": False,
            "open_browser": False,
        }
        values.update(overrides)
        return SimpleNamespace(**values)

    def test_profiles_require_exact_remote_url_and_matching_private_port(self):
        with self.assertRaisesRegex(ValueError, "public-url"):
            serve_network_profile(
                self._args(
                    host="0.0.0.0",
                    allow_insecure_remote=True,
                )
            )
        with self.assertRaisesRegex(ValueError, "must match"):
            serve_network_profile(
                self._args(
                    host="0.0.0.0",
                    public_url="http://gpu-box.local:8098",
                    allow_insecure_remote=True,
                )
            )
        with self.assertRaisesRegex(ValueError, "exact"):
            serve_network_profile(
                self._args(
                    host="0.0.0.0",
                    public_url="https://pandrator.example",
                    proxy_hops=1,
                    trusted_host=["*.example"],
                )
            )

    def test_https_profile_bootstraps_owner_without_leaking_secret(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        args = self._args(
            host="127.0.0.1",
            public_url="https://pandrator.example",
            proxy_hops=1,
            # The serve command records its startup in the data folder.
            data_dir=folder.name,
        )
        paths = SimpleNamespace(root=Path("data-root"))
        database = mock.Mock()
        authentication = mock.Mock()
        authentication.initialized.return_value = False
        services = mock.Mock()
        application = SimpleNamespace(extensions={"pandrator": {"services": services}})
        with (
            mock.patch.dict(
                os.environ,
                {"PANDRATOR_OWNER_PASSWORD": "remote-owner-password"},
                clear=False,
            ),
            mock.patch(
                "pandrator.web.cli._database",
                return_value=(paths, database),
            ),
            mock.patch(
                "pandrator.web.cli.AuthService",
                return_value=authentication,
            ),
            mock.patch(
                "pandrator.web.cli.create_app",
                return_value=application,
            ) as create_app,
            mock.patch(
                "pandrator.web.cli.waitress_serve",
                side_effect=wait_for_the_opened_app,
            ) as serve,
        ):
            result = command_serve(args)
            password_still_present = "PANDRATOR_OWNER_PASSWORD" in os.environ

        self.assertEqual(0, result)
        self.assertFalse(password_still_present)
        authentication.initialize_owner.assert_called_once_with(
            "remote-owner-password"
        )
        database.dispose.assert_called_once_with()
        self.assertTrue(create_app.call_args.kwargs["secure_cookies"])
        self.assertIn(
            "pandrator.example",
            create_app.call_args.kwargs["trusted_hosts"],
        )
        serve.assert_called_once()
        # The reverse proxy's forwarded headers reach the app that reads them.
        self.assertEqual(1, create_app.call_args.kwargs["proxy_hops"])
        self.assertTrue(serve.call_args.kwargs["trust_loopback_proxy"])
        services.close.assert_called_once_with()


def _request(port, method, path, headers, body=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


class KeepLoopbackProxyHeadersTests(unittest.TestCase):
    def test_forwarded_headers_survive_only_from_a_loopback_peer(self):
        seen = []

        def application(environ, start_response):
            seen.append(environ)
            start_response("200 OK", [("Content-Type", "text/plain")])
            return [b""]

        wrapped = keep_loopback_proxy_headers(application)
        for remote, kept in (
            ("127.0.0.1", True),
            ("::ffff:127.0.0.1", True),
            ("203.0.113.9", False),
        ):
            with self.subTest(remote=remote):
                environ = {
                    "REMOTE_ADDR": remote,
                    "HTTP_X_FORWARDED_FOR": "198.51.100.1",
                    "HTTP_X_FORWARDED_PROTO": "https",
                }
                wrapped(environ, lambda *args, **kwargs: None)
                self.assertEqual(kept, "HTTP_X_FORWARDED_FOR" in seen[-1])
                self.assertEqual(kept, "HTTP_X_FORWARDED_PROTO" in seen[-1])


class ManagerBehindLoopbackProxyTests(unittest.TestCase):
    """Through a real waitress server, as the daemon starts it."""

    secret = "n" * 43

    def _serve(self, directory):
        # Remote access needs a fixed port; take one that is free right now.
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            free_port = probe.getsockname()[1]
        exposure = EndpointExposure(
            mode=AccessMode.HTTPS_PROXY,
            bind_host="127.0.0.1",
            port=free_port,
            public_url="https://manager.example",
            proxy_hops=1,
        )
        application = create_application(directory)
        application.instance_id = "proxy-test"
        supervisor = ProcessSupervisor(
            application.context,
            application.store,
            manager_instance_id="proxy-test",
        )
        api = create_api(
            application,
            supervisor,
            client_secret=self.secret,
            manager_exposure=exposure,
        )
        server = create_manager_server(api, exposure)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()

        def stop():
            server.close()
            thread.join(timeout=30)

        self.addCleanup(stop)
        return free_port

    def test_visitor_forwarded_by_a_local_proxy_is_not_the_local_credential_holder(self):
        forwarded = {
            "Host": "manager.example",
            "X-Forwarded-For": "203.0.113.9",
            "X-Forwarded-Host": "manager.example",
            "X-Forwarded-Port": "443",
            "X-Forwarded-Proto": "https",
        }
        with tempfile.TemporaryDirectory() as directory:
            port = self._serve(directory)
            refused, _headers, _body = _request(
                port,
                "POST",
                "/v1/recovery-sessions",
                {
                    **forwarded,
                    "Authorization": f"Bearer {self.secret}",
                    "Content-Type": "application/json",
                    "Idempotency-Key": "forwarded-visitor",
                },
                body=b"{}",
            )
            _status, headers, _body = _request(port, "GET", "/v1/health", forwarded)

        self.assertEqual(401, refused)
        self.assertEqual(
            "max-age=31536000",
            headers.get("Strict-Transport-Security"),
        )

    def test_local_credential_still_works_without_forwarded_headers(self):
        with tempfile.TemporaryDirectory() as directory:
            port = self._serve(directory)
            status, _headers, _body = _request(
                port,
                "POST",
                "/v1/recovery-sessions",
                {
                    "Host": "manager.example",
                    "Authorization": f"Bearer {self.secret}",
                    "Content-Type": "application/json",
                    "Idempotency-Key": "local-credential",
                },
                body=b"{}",
            )

        self.assertEqual(200, status)


class LocalProbeBehindProxyTests(unittest.TestCase):
    def test_supervisor_probe_ignores_a_dead_http_proxy(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            dead_port = probe.getsockname()[1]
        dead_proxy = f"http://127.0.0.1:{dead_port}"
        body = b'{"status": "ok"}'

        class HealthHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                del format, args

        server = ThreadingHTTPServer(("127.0.0.1", 0), HealthHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        spec = SimpleNamespace(
            service_id="pandrator-api",
            readiness=HealthProbeSpec(
                kind="http",
                url=f"http://127.0.0.1:{server.server_port}/health",
                timeout_seconds=2,
            ),
        )
        environment = {
            "HTTP_PROXY": dead_proxy,
            "http_proxy": dead_proxy,
            "NO_PROXY": "",
            "no_proxy": "",
        }
        with mock.patch.dict(os.environ, environment):
            result = probe_health(spec)

        self.assertEqual(HealthState.HEALTHY, result.state)


class _TrackingSupervisor:
    """A fake supervisor that records which address each start used."""

    def __init__(self, running, failing_service=None):
        self.running = set(running)
        self.failing_service = failing_service
        self.specs = {
            service_id: SimpleNamespace(
                service_id=service_id,
                executable=__file__,
                bind_host="127.0.0.1",
                port=8097,
            )
            for service_id in (PANDRATOR_API_SERVICE, PANDRATOR_WORKER_SERVICE)
        }
        self.started_hosts = []

    def snapshot(self, *, wait_seconds=-1):
        del wait_seconds
        return [
            ManagedService(
                id=service_id,
                component_id="pandrator",
                service_key=service_id,
                desired_running=True,
                process=_PROCESS if service_id in self.running else None,
            )
            for service_id in _PANDRATOR_SERVICES
        ]

    def spec(self, service_id):
        return self.specs.get(service_id)

    def unregister(self, service_id):
        self.specs.pop(service_id, None)

    def replace_spec(self, specification):
        self.specs[specification.service_id] = specification

    def stop(self, service_id):
        self.running.discard(service_id)

    def start(self, service_id, cancellation=None, stoppable=True):
        del cancellation
        if service_id == self.failing_service:
            self.failing_service = None
            raise RuntimeError(f"{service_id} did not start")
        self.running.add(service_id)
        self.started_hosts.append((service_id, self.specs[service_id].bind_host))


class NetworkChangeRollbackTests(unittest.TestCase):
    """A failed change puts the previous access and running services back."""

    secret = "r" * 43

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.application = create_application(directory.name)
        self.application.instance_id = "network-rollback-test"
        layout = self.application.context.layout
        layout.data.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(layout.data / "pandrator.sqlite3")) as database, database:
            database.execute("create table owner_account(id integer)")
            database.execute("insert into owner_account values(1)")
        installed = [
            {"definition": {"id": "pandrator"}, "inspection": {"state": "present"}}
        ]
        patcher = mock.patch.object(
            self.application, "list_components", return_value=installed
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _change(self, failing_service):
        supervisor = _TrackingSupervisor(
            {PANDRATOR_API_SERVICE, PANDRATOR_WORKER_SERVICE},
            failing_service,
        )
        seen_hosts = []

        def specs(_layout, *, exposure, preferences):
            del preferences
            seen_hosts.append(exposure.bind_host)
            return tuple(
                SimpleNamespace(
                    service_id=service_id,
                    executable=__file__,
                    bind_host=exposure.bind_host,
                    port=exposure.port,
                )
                for service_id in (PANDRATOR_API_SERVICE, PANDRATOR_WORKER_SERVICE)
            )

        api = create_api(
            self.application,
            supervisor,
            client_secret=self.secret,
            manager_exposure=EndpointExposure(port=0),
        )
        with mock.patch.object(runtime_module, "pandrator_runtime_specs", specs):
            response = api.test_client().put(
                "/v1/network/application",
                headers={
                    "Authorization": f"Bearer {self.secret}",
                    "Idempotency-Key": "network-rollback",
                },
                json={
                    "exposure": {
                        "mode": "private_network",
                        "bind_host": "0.0.0.0",
                        "port": 8097,
                        "public_url": "http://box.lan:8097",
                        "trusted_hosts": [],
                        "proxy_hops": 0,
                        "allow_insecure_remote": True,
                    },
                    "restart_if_running": True,
                },
            )
        return response, supervisor, seen_hosts

    def _assert_rollback(self, failing_service):
        response, supervisor, seen_hosts = self._change(failing_service)

        self.assertEqual(409, response.status_code, response.get_json())
        saved = load_network_configuration(self.application.context.layout)
        self.assertEqual(AccessMode.LOCAL, saved.application.mode)
        self.assertEqual("127.0.0.1", saved.application.bind_host)
        self.assertEqual(
            {PANDRATOR_API_SERVICE, PANDRATOR_WORKER_SERVICE},
            supervisor.running,
        )
        self.assertEqual("0.0.0.0", seen_hosts[0])
        self.assertEqual("127.0.0.1", seen_hosts[-1])
        self.assertEqual(
            ("127.0.0.1", "127.0.0.1"),
            tuple(host for _, host in supervisor.started_hosts[-2:]),
        )
        message = response.get_json()["error"]["message"]
        self.assertIn("did not start", message)
        self.assertIn("previous network access", message)
        self.assertIn("running again", message)

    def test_api_start_failure_restores_the_previous_access_and_services(self):
        self._assert_rollback(PANDRATOR_API_SERVICE)

    def test_worker_start_failure_restores_the_previous_access_and_services(self):
        self._assert_rollback(PANDRATOR_WORKER_SERVICE)


class RecoveryNetworkAssetTests(unittest.TestCase):
    def test_recovery_bundle_exposes_guided_network_controls_without_inline_style(self):
        root = (
            Path(__file__).resolve().parents[1]
            / "pandrator_manager"
            / "recovery_ui"
            / "static"
        )
        html = (root / "index.html").read_text(encoding="utf-8")
        script = (root / "app.js").read_text(encoding="utf-8")
        self.assertIn("Use Pandrator from another device", html)
        self.assertIn("private_network", html)
        self.assertIn("/v1/network/application", script)
        self.assertNotIn(".style.gridColumn", script)
        self.assertNotIn(".style.width", script)


if __name__ == "__main__":
    unittest.main()
