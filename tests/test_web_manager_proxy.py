import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import psutil
import requests

from pandrator.web.api import create_app
from pandrator.web.auth import BootstrapTokenStore
from pandrator.web.manager_proxy import (
    LocalManagerProxy,
    ManagerConnection,
    ManagerProxyError,
)


class FakeManagerResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.headers = {"X-Pandrator-Manager-Instance": "fixture"}

    def json(self):
        return self._payload

    def close(self):
        pass


class LocalManagerProxyTests(unittest.TestCase):
    def test_inventory_uses_aggregate_endpoint(self):
        proxy = LocalManagerProxy()
        payload = {
            "health": {"status": "ok"},
            "status": {"ready": True},
            "components": ("component",),
            "services": ("service",),
        }
        with mock.patch.object(
            proxy,
            "request_json",
            return_value=(payload, 200),
        ) as request_json:
            result = proxy.inventory()

        self.assertEqual(
            {
                "health": payload["health"],
                "status": payload["status"],
                "components": ["component"],
                "services": ["service"],
            },
            result,
        )
        request_json.assert_called_once_with(
            "GET",
            "/v1/inventory",
            timeout=10,
        )

    def test_inventory_falls_back_to_legacy_requests_on_not_found(self):
        proxy = LocalManagerProxy()
        with mock.patch.object(
            proxy,
            "request_json",
            side_effect=[
                ManagerProxyError(
                    "manager_request_failed",
                    "not found",
                    status=404,
                ),
                ({"status": "ok"}, 200),
                ({"ready": True}, 200),
                ({"items": ["component"]}, 200),
                ({"items": ["service"]}, 200),
            ],
        ) as request_json:
            result = proxy.inventory()

        self.assertEqual(
            {
                "health": {"status": "ok"},
                "status": {"ready": True},
                "components": ["component"],
                "services": ["service"],
            },
            result,
        )
        self.assertEqual(
            [
                mock.call("GET", "/v1/inventory", timeout=10),
                mock.call("GET", "/v1/health", timeout=3),
                mock.call("GET", "/v1/status", timeout=3),
                mock.call("GET", "/v1/components", timeout=10),
                mock.call("GET", "/v1/services", timeout=10),
            ],
            request_json.call_args_list,
        )

    def test_inventory_does_not_fall_back_for_other_errors(self):
        proxy = LocalManagerProxy()
        error = ManagerProxyError(
            "manager_unavailable",
            "manager unavailable",
            status=503,
        )
        with (
            mock.patch.object(
                proxy,
                "request_json",
                side_effect=error,
            ) as request_json,
            self.assertRaisesRegex(ManagerProxyError, "manager unavailable"),
        ):
            proxy.inventory()

        request_json.assert_called_once_with(
            "GET",
            "/v1/inventory",
            timeout=10,
        )

    def test_a_slow_request_does_not_block_a_fast_one(self):
        proxy = LocalManagerProxy()
        release = threading.Event()
        slow_started = threading.Event()
        results = {}
        errors = []

        def request(_session, _method, url, **_kwargs):
            if url.endswith("/v1/doctor"):
                slow_started.set()
                if not release.wait(120):
                    raise AssertionError("slow request was never released")
            return FakeManagerResponse({"instance_id": "fixture", "ok": True})

        def slow():
            try:
                results["slow"] = proxy.request_json("GET", "/v1/doctor", timeout=120)
            except BaseException as error:  # noqa: BLE001 - reported by the test
                errors.append(error)

        with (
            mock.patch.object(
                proxy,
                "discover",
                return_value=ManagerConnection(
                    "http://manager.invalid", "fixture", "fixture-secret"
                ),
            ),
            mock.patch.object(requests.Session, "request", new=request),
        ):
            thread = threading.Thread(target=slow)
            thread.start()
            try:
                self.assertTrue(slow_started.wait(30))
                fast = proxy.request_json("GET", "/v1/health", timeout=3)
                self.assertEqual(({"instance_id": "fixture", "ok": True}, 200), fast)
                self.assertEqual({}, results)
            finally:
                release.set()
                thread.join(timeout=30)
            self.assertFalse(thread.is_alive())
        self.assertEqual([], errors)
        self.assertEqual(({"instance_id": "fixture", "ok": True}, 200), results["slow"])

    def test_inventory_is_cached_for_five_seconds_and_dropped_after_a_change(self):
        proxy = LocalManagerProxy()
        clock = [100.0]
        calls = []

        def request(_session, method, url, **_kwargs):
            calls.append((method, url.rsplit("/v1/", 1)[-1]))
            if url.endswith("/v1/inventory"):
                return FakeManagerResponse(
                    {"health": {}, "status": {}, "components": [], "services": []}
                )
            if url.endswith("/v1/health"):
                return FakeManagerResponse({"instance_id": "fixture"})
            if url.endswith("/v1/plans"):
                return FakeManagerResponse({"id": "plan"}, status_code=201)
            raise AssertionError(url)

        with (
            mock.patch.object(
                proxy,
                "discover",
                return_value=ManagerConnection(
                    "http://manager.invalid", "fixture", "fixture-secret"
                ),
            ),
            mock.patch.object(requests.Session, "request", new=request),
            mock.patch(
                "pandrator.web.manager_proxy.monotonic",
                side_effect=lambda: clock[0],
            ),
        ):
            proxy.inventory()
            proxy.inventory()
            proxy.request_json("GET", "/v1/health")
            proxy.inventory()
            self.assertEqual(
                1, sum(1 for _method, path in calls if path == "inventory")
            )
            clock[0] += 5.1
            proxy.inventory()
            self.assertEqual(
                2, sum(1 for _method, path in calls if path == "inventory")
            )
            proxy.request_json("POST", "/v1/plans", body={})
            proxy.inventory()
            self.assertEqual(
                3, sum(1 for _method, path in calls if path == "inventory")
            )

    def test_inventory_started_before_a_change_is_not_cached_after_it(self):
        proxy = LocalManagerProxy()
        inventory_started = threading.Event()
        release_inventory = threading.Event()
        calls = []
        inventory_count = [0]
        errors = []
        results = {}

        def request(_session, method, url, **_kwargs):
            calls.append((method, url.rsplit("/v1/", 1)[-1]))
            if url.endswith("/v1/inventory"):
                inventory_count[0] += 1
                if inventory_count[0] == 1:
                    inventory_started.set()
                    if not release_inventory.wait(120):
                        raise AssertionError("inventory request was never released")
                    state = "before"
                else:
                    state = "after"
                return FakeManagerResponse(
                    {
                        "health": {"state": state},
                        "status": {},
                        "components": [],
                        "services": [],
                    }
                )
            if url.endswith("/v1/plans"):
                return FakeManagerResponse({"id": "plan"}, status_code=201)
            raise AssertionError(url)

        def first_inventory():
            try:
                results["first"] = proxy.inventory()
            except BaseException as error:  # noqa: BLE001 - reported by the test
                errors.append(error)

        with (
            mock.patch.object(
                proxy,
                "discover",
                return_value=ManagerConnection(
                    "http://manager.invalid", "fixture", "fixture-secret"
                ),
            ),
            mock.patch.object(requests.Session, "request", new=request),
        ):
            thread = threading.Thread(target=first_inventory)
            thread.start()
            try:
                self.assertTrue(inventory_started.wait(30))
                proxy.request_json("POST", "/v1/plans", body={})
                release_inventory.set()
                thread.join(timeout=30)
            finally:
                release_inventory.set()
            self.assertFalse(thread.is_alive())
            second = proxy.inventory()

        self.assertEqual([], errors)
        self.assertEqual({"state": "before"}, results["first"]["health"])
        self.assertEqual({"state": "after"}, second["health"])
        self.assertEqual(
            [("GET", "inventory"), ("POST", "plans"), ("GET", "inventory")], calls
        )

    def test_slower_inventory_read_does_not_replace_a_newer_cached_snapshot(self):
        proxy = LocalManagerProxy()
        first_started = threading.Event()
        installed = threading.Event()
        release_first = threading.Event()
        calls = []
        results = {}
        errors = []

        def request(_session, method, url, **_kwargs):
            endpoint = url.rsplit("/v1/", 1)[-1]
            calls.append((method, endpoint))
            if endpoint == "inventory":
                if sum(1 for call in calls if call == ("GET", "inventory")) == 1:
                    first_started.set()
                    if not release_first.wait(120):
                        raise AssertionError("first inventory request was never released")
                    state = "before"
                else:
                    self.assertTrue(installed.is_set())
                    state = "after"
                return FakeManagerResponse(
                    {
                        "health": {"state": state},
                        "status": {},
                        "components": [],
                        "services": [],
                    }
                )
            raise AssertionError(url)

        def slow_read():
            try:
                results["first"] = proxy.inventory()
            except BaseException as error:  # noqa: BLE001 - reported by the test
                errors.append(error)

        with (
            mock.patch.object(
                proxy,
                "discover",
                return_value=ManagerConnection(
                    "http://manager.invalid", "fixture", "fixture-secret"
                ),
            ),
            mock.patch.object(requests.Session, "request", new=request),
        ):
            thread = threading.Thread(target=slow_read)
            thread.start()
            try:
                self.assertTrue(first_started.wait(30))
                # The Manager installs on its own; the proxy's generation does not change.
                installed.set()
                second = proxy.inventory()
                release_first.set()
                thread.join(timeout=30)
            finally:
                release_first.set()
            self.assertFalse(thread.is_alive())
            third = proxy.inventory()

        self.assertEqual([], errors)
        self.assertEqual({"state": "before"}, results["first"]["health"])
        self.assertEqual({"state": "after"}, second["health"])
        self.assertEqual({"state": "after"}, third["health"])
        self.assertEqual(2, sum(1 for call in calls if call == ("GET", "inventory")))

    def test_discovery_rejects_non_loopback_descriptor(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            descriptor = state / "connection.json"
            credential = state / "client.secret"
            credential.write_text("s" * 43, encoding="utf-8")
            process = psutil.Process()
            descriptor.write_text(
                json.dumps(
                    {
                        "base_url": "http://example.test:9000",
                        "instance_id": "fixture",
                        "pid": process.pid,
                        "process_create_time": process.create_time(),
                        "executable": process.exe(),
                    }
                ),
                encoding="utf-8",
            )
            proxy = LocalManagerProxy(
                descriptor_path=descriptor,
                credential_path=credential,
            )
            with self.assertRaisesRegex(
                ManagerProxyError,
                "safe loopback",
            ):
                proxy.discover()

    def test_discovery_rejects_credential_outside_manager_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state"
            state.mkdir()
            descriptor = state / "connection.json"
            credential = root / "other.secret"
            credential.write_text("s" * 43, encoding="utf-8")
            process = psutil.Process()
            descriptor.write_text(
                json.dumps(
                    {
                        "base_url": "http://127.0.0.1:9000",
                        "instance_id": "fixture",
                        "pid": process.pid,
                        "process_create_time": process.create_time(),
                        "executable": process.exe(),
                    }
                ),
                encoding="utf-8",
            )
            proxy = LocalManagerProxy(
                descriptor_path=descriptor,
                credential_path=credential,
            )
            with self.assertRaisesRegex(
                ManagerProxyError,
                "outside manager state",
            ):
                proxy.discover()


class ManagerProxyRouteTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        bootstrap = BootstrapTokenStore()
        token = bootstrap.issue()
        self.environment = mock.patch.dict(
            os.environ,
            {"PANDRATOR_MANAGER_DESCRIPTOR": str(Path(self.temporary.name) / "missing.json")},
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.app = create_app(
            data_root=self.temporary.name,
            testing=True,
            bootstrap_tokens=bootstrap,
        )
        self.addCleanup(
            self.app.extensions["pandrator"]["database"].dispose
        )
        self.client = self.app.test_client()
        self.csrf = self.client.post(
            "/api/v1/auth/bootstrap",
            json={"token": token},
        ).get_json()["csrf_token"]

    def test_unavailable_manager_is_a_nonfatal_status(self):
        response = self.client.get("/api/v1/manager/status")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.get_json()["available"])
        self.assertTrue(response.get_json()["configured"])

    def test_remote_browser_cannot_mutate_host_by_default(self):
        with mock.patch.object(
            LocalManagerProxy,
            "request_json",
            return_value=({"id": "not-called"}, 201),
        ) as request_json:
            response = self.client.post(
                "/api/v1/manager/plans",
                json={"kind": "install", "desired": {}},
                headers={"X-CSRF-Token": self.csrf},
                environ_base={"REMOTE_ADDR": "10.2.3.4"},
            )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            response.get_json()["error"]["code"],
            "local_manager_access_required",
        )
        request_json.assert_not_called()

    def test_loopback_browser_forwards_only_typed_manager_resource(self):
        manager_plan = {"id": "plan-one", "digest": "digest"}
        with mock.patch.object(
            LocalManagerProxy,
            "request_json",
            return_value=(manager_plan, 201),
        ) as request_json:
            response = self.client.post(
                "/api/v1/manager/plans",
                json={"kind": "install", "desired": {}},
                headers={
                    "X-CSRF-Token": self.csrf,
                    "Idempotency-Key": "browser-key",
                },
            )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json(), manager_plan)
        request_json.assert_called_once_with(
            "POST",
            "/v1/plans",
            body={"kind": "install", "desired": {}},
            idempotency_key="browser-key",
            timeout=30,
        )

    def test_updates_are_passed_on(self):
        with mock.patch.object(
            LocalManagerProxy, "request_json", return_value=({"ok": True}, 200)
        ) as request_json:
            for path in ("updates", "updates?refresh=1", "updates?x=/v1/plans"):
                response = self.client.get(f"/api/v1/manager/{path}")
                self.assertEqual(response.get_json(), {"ok": True})
        self.assertEqual(
            [item.args for item in request_json.call_args_list],
            [
                ("GET", "/v1/updates"),
                ("GET", "/v1/updates?refresh=1"),
                ("GET", "/v1/updates"),
            ],
        )

    def test_signed_release_plan_is_typed_and_forwarded_without_keys(self):
        signed_manifest = {
            "signed": {
                "schema_version": 1,
                "product": "pandrator",
            },
            "signatures": [{"key_id": "release", "signature": "value"}],
        }
        with mock.patch.object(
            LocalManagerProxy,
            "request_json",
            return_value=({"id": "release-plan"}, 201),
        ) as request_json:
            response = self.client.post(
                "/api/v1/manager/releases/plans",
                json={
                    "manifest": signed_manifest,
                    "expected_revision": 7,
                    "offline": True,
                    "start_after_activation": False,
                },
                headers={
                    "X-CSRF-Token": self.csrf,
                    "Idempotency-Key": "signed-release-plan",
                },
            )
        self.assertEqual(response.status_code, 201)
        request_json.assert_called_once_with(
            "POST",
            "/v1/releases/plans",
            body={
                "manifest": signed_manifest,
                "expected_revision": 7,
                "offline": True,
                "start_after_activation": False,
            },
            idempotency_key="signed-release-plan",
            timeout=30,
        )

    def test_release_plan_rejects_ad_hoc_trust_inputs(self):
        response = self.client.post(
            "/api/v1/manager/releases/plans",
            json={
                "manifest": {"signed": {}, "signatures": []},
                "public_key": "caller-controlled",
            },
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(
            response.get_json()["error"]["code"],
            "validation_error",
        )

    def test_uninstalling_everything_is_not_offered_here(self):
        """Only the Manager's own page does it, after a typed word."""

        with mock.patch.object(LocalManagerProxy, "request_json") as request_json:
            response = self.client.post(
                "/api/v1/manager/uninstall/plans",
                json={"purge_data": True},
                headers={"X-CSRF-Token": self.csrf},
            )
            plan = self.client.post(
                "/api/v1/manager/plans",
                json={"kind": "uninstall", "desired": {}},
                headers={"X-CSRF-Token": self.csrf},
            )
        self.assertIn(response.status_code, {404, 405})
        self.assertIn(plan.status_code, {400, 422})
        request_json.assert_not_called()

    def test_remove_plan_reports_managed_provider_binding_impact(self):
        configured = self.client.put(
            "/api/v1/settings/services.tts",
            json={
                "value": {
                    "service": "XTTS",
                    "provider_configs": [
                        {
                            "id": "xtts",
                            "name": "XTTS",
                            "connection_mode": "managed_local",
                            "managed_service_id": "tts.xtts",
                            "api_base": "http://external.example.test:8020",
                        }
                    ],
                }
            },
            headers={
                "X-CSRF-Token": self.csrf,
                "If-Match": '"0"',
            },
        )
        self.assertEqual(configured.status_code, 200, configured.get_json())
        with mock.patch.object(
            LocalManagerProxy,
            "request_json",
            return_value=({"id": "remove-plan", "digest": "d" * 64}, 201),
        ):
            response = self.client.post(
                "/api/v1/manager/plans",
                json={
                    "kind": "remove",
                    "desired": {"xtts": {"present": False}},
                },
                headers={
                    "X-CSRF-Token": self.csrf,
                    "Idempotency-Key": "remove-plan-key",
                },
            )
        self.assertEqual(response.status_code, 201, response.get_json())
        impacts = response.get_json()["application_impacts"][
            "managed_provider_bindings"
        ]
        self.assertEqual(impacts[0]["service_id"], "tts.xtts")
        self.assertTrue(impacts[0]["selected_default"])


if __name__ == "__main__":
    unittest.main()
