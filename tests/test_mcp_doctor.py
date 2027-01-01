import json
import ssl
import tempfile
import threading
import unittest
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

from pandrator_mcp.catalog import ACTION_CATALOG
from pandrator_mcp.compatibility import (
    REQUIRED_MANAGER_OPERATION_IDS,
    REQUIRED_READ_OPERATION_IDS,
)
from pandrator_mcp.credentials import (
    CredentialReference,
    CredentialResolver,
    EnvironmentCredentialBackend,
)
from pandrator_mcp.doctor import DoctorReport, diagnose_target
from pandrator_mcp.errors import PandratorMcpError
from pandrator_mcp.network_policy import TargetMode
from pandrator_mcp.settings import McpSettings
from pandrator_mcp.targets import (
    TargetIdentityExpectation,
    TargetProfile,
    TargetStore,
)
from tests.test_mcp_application_client import create_test_ca

TOOL_OPERATIONS = {
    operation for action in ACTION_CATALOG.list() for operation in action.operation_ids
}


class DoctorTests(unittest.TestCase):
    def _diagnose(
        self,
        *,
        version: str = "0.23.2",
        lacking: frozenset[str] = frozenset(),
        workers: tuple[bool, ...] = (True, True),
        **profile: Any,
    ) -> DoctorReport:
        """What the doctor says about a small stand-in of Pandrator behind real TLS."""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ca_path, certificate_path, key_path = create_test_ca(root)
            origin_holder: dict[str, str] = {}
            token = "doctor-test-secret"

            class Handler(BaseHTTPRequestHandler):
                def _send(self, payload: dict[str, Any], status: int = 200):
                    body = json.dumps(payload).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_GET(self):
                    path = self.path.split("?", 1)[0]
                    if path == "/api/v1/health":
                        self._send(
                            {
                                "status": "ok",
                                "service": "pandrator",
                                "version": version,
                                "migration": "ready",
                            }
                        )
                        return
                    if path == "/api/v1/openapi.json":
                        operations = sorted(
                            (
                                REQUIRED_READ_OPERATION_IDS
                                | REQUIRED_MANAGER_OPERATION_IDS
                                | TOOL_OPERATIONS
                            )
                            - lacking
                        )
                        self._send(
                            {
                                "openapi": "3.1.0",
                                "info": {"version": "1.0.0"},
                                "paths": {
                                    f"/contract/{index}": {"get": {"operationId": operation}}
                                    for index, operation in enumerate(operations)
                                },
                            }
                        )
                        return
                    if self.headers.get("Authorization") != f"Bearer {token}":
                        self._send({"error": "unauthorized"}, status=401)
                        return
                    if path == "/api/v1/system/identity":
                        self._send(
                            {
                                "schema_version": "1",
                                "service": "pandrator",
                                "instance_id": "application-id",
                                "application_version": version,
                                "api_version": "v1",
                                "protocol_version": "v1",
                                "canonical_origin": origin_holder["origin"],
                                "managed": True,
                                "manager_instance_id": "manager-id",
                            }
                        )
                    elif path == "/api/v1/capabilities":
                        self._send({"snapshot": "available"})
                    elif path == "/api/v1/manager/status":
                        self._send({"available": True, "state": "ready"})
                    elif path == "/api/v1/manager/services":
                        names = ("pandrator.worker", "pandrator.worker.2")
                        items = [
                            {"id": name, "process": {"pid": 1} if running else None}
                            for name, running in zip(names, workers, strict=True)
                        ]
                        self._send({"items": [{"id": "pandrator.api", "process": {}}, *items]})
                    else:
                        self._send({"error": "missing"}, status=404)

                def log_message(self, _format: str, *_args: Any) -> None:
                    return

            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(certificate_path, key_path)
            server.socket = tls.wrap_socket(server.socket, server_side=True)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                origin = f"https://127.0.0.1:{server.server_address[1]}"
                origin_holder["origin"] = origin
                config = root / "targets.json"
                TargetStore(config).put(
                    TargetProfile(
                        name="private",
                        mode=TargetMode.PRIVATE_NETWORK,
                        application_origin=origin,
                        allowed_private_cidrs=("127.0.0.0/8",),
                        ca_bundle=str(ca_path),
                        application_credential=CredentialReference(
                            backend="environment",
                            reference="PANDRATOR_DOCTOR_TOKEN",
                            audience="application",
                        ),
                        expected_identity=TargetIdentityExpectation(
                            application_instance_id="application-id",
                            canonical_application_origin=origin,
                            manager_instance_id="manager-id",
                        ),
                        **profile,
                    )
                )
                report = diagnose_target(
                    McpSettings(
                        target_name="private",
                        configuration_path=config,
                    ),
                    credentials=CredentialResolver(
                        (
                            EnvironmentCredentialBackend(
                                environment={"PANDRATOR_DOCTOR_TOKEN": token}
                            ),
                        )
                    ),
                )
                serialized = report.model_dump_json()
                self.assertNotIn(token, serialized)
                self.assertNotIn("PANDRATOR_DOCTOR_TOKEN", serialized)
                return report
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=30)

    def _states(self, report: DoctorReport) -> dict[str, str]:
        return {check.layer: check.state for check in report.checks}

    def _message(self, report: DoctorReport, layer: str) -> str:
        return next(check.message for check in report.checks if check.layer == layer)

    def test_layered_private_https_diagnostics(self):
        report = self._diagnose()
        self.assertTrue(report.healthy)
        self.assertEqual(
            [
                "configuration",
                "dns_route",
                "tls",
                "application",
                "api",
                "authentication",
                "identity",
                "compatibility",
                "manager",
                "capabilities",
                "worker",
            ],
            [check.layer for check in report.checks],
        )
        self.assertEqual({"pass"}, set(self._states(report).values()))

    def test_a_stopped_worker_is_not_healthy(self):
        report = self._diagnose(workers=(False, False))
        self.assertFalse(report.healthy)
        self.assertEqual("fail", self._states(report)["worker"])
        self.assertIn("queued jobs wait", self._message(report, "worker"))
        self.assertIn("1 of 2", self._message(self._diagnose(workers=(True, False)), "worker"))

    def test_the_tools_an_older_application_cannot_serve_are_named(self):
        report = self._diagnose(
            version="0.21.0", lacking=frozenset({"createDispatchRun", "repairGenerationTiming"})
        )
        check = next(item for item in report.checks if item.layer == "compatibility")
        self.assertEqual("warning", check.state)
        self.assertEqual(
            ["pandrator_create_dispatch_run", "pandrator_repair_generation_timing"],
            sorted(check.details["missing_tools"]),
        )
        self.assertEqual("fail", self._states(self._diagnose(version="0.8.16"))["compatibility"])
        # A tool for several kinds of work needs the address of each of them.
        report = self._diagnose(
            version="0.21.0", lacking=frozenset({"claimMediaEditDispatchBatch"})
        )
        check = next(item for item in report.checks if item.layer == "compatibility")
        self.assertEqual(["pandrator_claim_dispatch_batch"], check.details["missing_tools"])

    def test_an_access_that_ends_soon_is_announced(self):
        def after(**ahead: int) -> str:
            return (datetime.now(UTC) + timedelta(minutes=5, **ahead)).isoformat()

        for ends, state, words in (
            (after(days=3), "warning", "ends in 3 days"),
            (after(days=20), "pass", "more than a week"),
            (after(days=-2), "fail", "has expired"),
        ):
            with self.subTest(state):
                report = self._diagnose(credential_expires_at=ends)
                self.assertEqual(state, self._states(report)["credential"])
                self.assertIn(words, self._message(report, "credential"))
        self.assertIn("pandrator-mcp target login private", self._message(report, "credential"))

    def test_the_emergency_access_is_tried_before_the_emergency(self):
        recovery = {
            "manager_recovery_origin": "https://127.0.0.1:9443",
            "manager_recovery_credential": CredentialReference(
                backend="environment", reference="RECOVERY", audience="manager_recovery"
            ),
        }
        with patch("pandrator_mcp.doctor.RecoveryManagerGateway") as gateway:
            self.assertEqual("pass", self._states(self._diagnose(**recovery))["recovery"])
            gateway.return_value.status.side_effect = PandratorMcpError(
                "recovery_enrollment_required", "The credential has expired."
            )
            report = self._diagnose(**recovery)
        self.assertEqual("fail", self._states(report)["recovery"])
        self.assertFalse(report.healthy)


if __name__ == "__main__":
    unittest.main()
