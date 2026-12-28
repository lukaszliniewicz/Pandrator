import io
import json
import tempfile
import time
import unittest
import uuid
import zipfile
from pathlib import PureWindowsPath
from unittest import mock

from pandrator_manager.api import create_api
from pandrator_manager.application import create_application
from pandrator_manager.diagnostics import DiagnosticRedactor
from pandrator_manager.models import (
    DesiredComponentState,
    OperationKind,
    OperationState,
    TaskState,
)
from pandrator_manager.network import (
    AccessMode,
    EndpointExposure,
    NetworkConfiguration,
    save_network_configuration,
)
from pandrator_manager.supervisor import ProcessSupervisor


class _FixedWindowsPath(PureWindowsPath):
    def expanduser(self):
        return self

    def resolve(self, strict=False):
        return self


class ManagerDiagnosticBundleTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.application = create_application(self.temporary.name)
        self.application.instance_id = "diagnostic-test"
        self.supervisor = ProcessSupervisor(
            self.application.context,
            self.application.store,
            manager_instance_id="diagnostic-test",
        )
        self.secret = "s" * 43
        self.api = create_api(
            self.application,
            self.supervisor,
            client_secret=self.secret,
        )
        self.client = self.api.test_client()
        self.auth = {"Authorization": f"Bearer {self.secret}"}

    def _failed_operation(self):
        plan = self.application.plan(
            kind=OperationKind.INSTALL,
            desired={"silero": DesiredComponentState()},
        )
        operation, _created = self.application.submit_operation(
            plan_id=plan.id,
            plan_digest=plan.digest,
            accepted_confirmations=tuple(
                confirmation.key for confirmation in plan.confirmations
            ),
            idempotency_key=str(uuid.uuid4()),
        )
        task = self.application.store.operation_tasks(operation.id)[0]
        self.application.store.update_operation_task(
            operation.id,
            task.task.id,
            state=TaskState.ROLLED_BACK,
            attempt=1,
            error={
                "code": "fixture_failure",
                "message": "access_token=do-not-share",
            },
        )
        operation.state = OperationState.FAILED
        operation.error_code = "fixture_failure"
        operation.error_message = (
            "Download failed at "
            "https://person:password@example.test/repo?token=do-not-share"
        )
        self.application.store.update_operation(operation)
        return operation

    def test_authenticated_bundle_is_bounded_and_redacted(self):
        operation = self._failed_operation()
        workspace = str(self.application.context.layout.workspace)
        log = self.application.context.layout.logs / "manager.log"
        log.write_text(
            "\n".join(
                (
                    f"workspace={workspace}",
                    "Authorization: Bearer private-token",
                    (
                        "source=https://person:password@example.test/"
                        "repo?token=query-secret"
                    ),
                )
            ),
            encoding="utf-8",
        )

        response = self.client.get(
            "/v1/diagnostics/bundle",
            headers=self.auth,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "application/zip")
        self.assertIn(
            "pandrator-diagnostics-",
            response.headers["Content-Disposition"],
        )
        with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
            names = set(archive.namelist())
            self.assertIn("README.txt", names)
            self.assertIn("summary.json", names)
            self.assertIn("logs/manager.log", names)
            self.assertFalse(
                any("sqlite" in name or "secret" in name for name in names)
            )
            combined = b"\n".join(
                archive.read(name)
                for name in sorted(names)
            ).decode("utf-8")
            summary = json.loads(archive.read("summary.json"))

        self.assertNotIn(workspace, combined)
        self.assertNotIn("do-not-share", combined)
        self.assertNotIn("private-token", combined)
        self.assertNotIn("query-secret", combined)
        self.assertNotIn("person:password", combined)
        self.assertIn("$WORKSPACE", combined)
        self.assertIn("Authorization: <redacted>", combined)
        self.assertEqual(
            summary["operations"][0]["id"],
            operation.id,
        )
        self.assertEqual(
            summary["operations"][0]["tasks"][0]["error"]["code"],
            "fixture_failure",
        )
        self.assertEqual(
            summary["operations"][0]["tasks"][0]["error"]["message"],
            "access_token=<redacted>",
        )

    def test_bundle_includes_the_tray_log_and_its_rotated_copy(self):
        logs = self.application.context.layout.logs
        (logs / "tray.log").write_text("tray current line\n", encoding="utf-8")
        (logs / "tray.log.1").write_text("tray older line\n", encoding="utf-8")
        response = self.client.get(
            "/v1/diagnostics/bundle",
            headers=self.auth,
        )
        self.assertEqual(response.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
            names = set(archive.namelist())
            self.assertIn("logs/tray.log", names)
            self.assertIn("logs/tray.log.1", names)
            self.assertIn(b"tray current line", archive.read("logs/tray.log"))
            self.assertIn(b"tray older line", archive.read("logs/tray.log.1"))

    def test_redactor_keeps_what_explains_an_error(self):
        layout = self.application.context.layout
        redact = DiagnosticRedactor(layout.workspace).text
        for line in (
            "KeyError: 'voice'",
            "max_tokens=4096 temperature=0.7",
            f"database is locked: {layout.workspace}/data/pandrator.sqlite3",
            f"see {layout.workspace}/data/logs/worker.log",
        ):
            self.assertEqual(
                line.replace(str(layout.workspace), "$WORKSPACE"), redact(line)
            )

    def test_redactor_takes_out_file_names_with_spaces(self):
        layout = self.application.context.layout
        redact = DiagnosticRedactor(layout.workspace).text
        folder = f"{layout.workspace}/data/sessions/s1"
        for line in (
            f"open('{folder}/Divorce hearing 2024.mp4') failed",
            f"No such file: {folder}/Divorce hearing 2024.mp4: gone",
        ):
            redacted = redact(line)
            self.assertNotIn("Divorce", redacted)
            self.assertNotIn("hearing", redacted)
            self.assertIn("/sessions/s1/.mp4", redacted)

    def test_redactor_is_not_held_up_by_a_long_line(self):
        redact = DiagnosticRedactor(self.application.context.layout.workspace).text
        started = time.monotonic()
        for word in ("a", "key", "token", "0123456789abcdef-"):
            redact(word * 40_000)
        self.assertLess(time.monotonic() - started, 10)

    def test_bundle_redacts_credentials_work_text_file_names_and_hosts(self):
        layout = self.application.context.layout
        workspace = layout.workspace
        save_network_configuration(
            layout,
            NetworkConfiguration(
                application=EndpointExposure(
                    mode=AccessMode.PRIVATE_NETWORK,
                    bind_host="0.0.0.0",
                    port=8097,
                    public_url="http://laptop.tail1234.ts.net:8097",
                    trusted_hosts=("laptop.tail1234.ts.net", "192.168.1.20"),
                    allow_insecure_remote=True,
                )
            ),
        )
        log = layout.logs / "manager.log"
        log.write_text(
            "\n".join(
                (
                    "Authorization: Basic dXNlcjpzM2NyZXQ=",
                    "HF_TOKEN=hf_AbCdEf123456",
                    "password: 'two words'",
                    "token=abcdef123456",
                    "api_key         =private-secret-value",
                    "PANDRATOR_BOOTSTRAP_TOKEN=abcdef123456",
                    "Cookie: session=private-cookie-value; theme=dark",
                    "provider admitted sk-1234567890abcdef1234",
                    "provider admitted hf_AbCdEf123456 directly",
                    "[parameters: ('Chapter one. My private diary entry.',)]",
                    (
                        "Running FFmpeg command: ffmpeg -i "
                        f"{workspace}/data/sessions/s1/Divorce_hearing.mp4 "
                        "-y out.wav"
                    ),
                    (
                        "Running FFmpeg command: ffmpeg -i "
                        f"{layout.data}/sessions/s2/Divorce_hearing.mp4 "
                        "-y out.wav"
                    ),
                    "Traceback (most recent call last):",
                    (
                        f'  File "{workspace}/app/versions/abc/pandrator/'
                        'web/cli.py", line 123, in run'
                    ),
                    "ValueError: [Errno 28] No space left on device (exit code 3)",
                )
            ),
            encoding="utf-8",
        )

        response = self.client.get(
            "/v1/diagnostics/bundle",
            headers=self.auth,
        )

        self.assertEqual(response.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
            combined = b"\n".join(
                archive.read(name)
                for name in sorted(archive.namelist())
            ).decode("utf-8")

        for secret in (
            "dXNlcjpzM2NyZXQ=",
            "hf_AbCdEf123456",
            "two words",
            "abcdef123456",
            "private-cookie-value",
            "private-secret-value",
            "sk-1234567890abcdef1234",
            "Chapter one",
            "My private diary entry",
            "Divorce_hearing",
            "laptop.tail1234.ts.net",
            "192.168.1.20",
        ):
            self.assertNotIn(secret, combined)
        self.assertIn("Authorization: <redacted>", combined)
        self.assertIn("HF_TOKEN=<redacted>", combined)
        self.assertIn("password: '<redacted>'", combined)
        self.assertIn("token=<redacted>", combined)
        self.assertIn("api_key         =<redacted>", combined)
        self.assertIn("PANDRATOR_BOOTSTRAP_TOKEN=<redacted>", combined)
        self.assertIn("Cookie: <redacted>", combined)
        self.assertNotIn("[parameters:", combined)
        self.assertIn(".mp4", combined)
        self.assertIn("host-1", combined)
        self.assertIn("host-2", combined)
        self.assertIn(
            'File "$WORKSPACE/app/versions/abc/pandrator/web/cli.py", '
            "line 123, in run",
            combined,
        )
        self.assertIn(
            "ValueError: [Errno 28] No space left on device (exit code 3)",
            combined,
        )
        self.assertIn("Traceback (most recent call last):", combined)

    def test_redactor_removes_escaped_windows_paths(self):
        workspace = _FixedWindowsPath(r"C:\Users\person\Pandrator")
        home = _FixedWindowsPath(r"C:\Users\person")
        with mock.patch(
            "pandrator_manager.diagnostics.Path.home",
            return_value=home,
        ):
            redact = DiagnosticRedactor(workspace).text
        escaped_workspace = str(workspace).replace("\\", "\\\\")
        escaped_file = str(
            workspace / "data" / "sessions" / "s1" / "Private.mp4"
        ).replace("\\", "\\\\")
        redacted = redact(
            f"FileNotFoundError: {escaped_file} in {escaped_workspace}"
        )
        self.assertNotIn("Private", redacted)
        self.assertNotIn("person", redacted)
        self.assertIn("$WORKSPACE", redacted)
        self.assertIn(".mp4", redacted)

    def test_redactor_continues_past_a_folder_with_a_dot(self):
        layout = self.application.context.layout
        redact = DiagnosticRedactor(layout.workspace).text
        line = (
            f"open('{layout.workspace}/data/sessions/s1/revision.2024/"
            "Private hearing.mp4') failed"
        )
        redacted = redact(line)
        self.assertNotIn("Private", redacted)
        self.assertNotIn("hearing", redacted)
        self.assertIn("/.2024/.mp4", redacted)

    def test_redactor_replaces_extensionless_names_under_data_folders(self):
        layout = self.application.context.layout
        redact = DiagnosticRedactor(layout.workspace).text
        for name in ("PrivateDiary", ".bashrc", "no-extension"):
            line = f"open('{layout.workspace}/data/uploads/{name}') failed"
            redacted = redact(line)
            self.assertNotIn(name, redacted)
            self.assertIn("/uploads/<name>", redacted)
        for kept in (
            "data/logs/worker.log",
            "data/models/MyVoice/model.pth",
        ):
            self.assertIn(kept, redact(f"{layout.workspace}/{kept}"))

    def test_tray_logs_come_last_and_take_at_most_one_mebibyte(self):
        layout = self.application.context.layout
        manager_text = "manager line\n" * 100
        service_text = "service line\n" * 100
        layout.logs.mkdir(parents=True, exist_ok=True)
        (layout.logs / "manager.log").write_text(manager_text, encoding="utf-8", newline="\n")
        services = layout.logs / "services"
        services.mkdir(parents=True, exist_ok=True)
        (services / "tts.log").write_text(service_text, encoding="utf-8", newline="\n")
        big = b"t" * (1024 * 1024 - 100)
        for name in ("tray.log", "tray.log.1", "tray.log.2", "tray.log.3"):
            (layout.logs / name).write_bytes(big)

        response = self.client.get(
            "/v1/diagnostics/bundle",
            headers=self.auth,
        )

        self.assertEqual(response.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
            names = set(archive.namelist())
            self.assertIn("logs/manager.log", names)
            self.assertIn("logs/services/tts.log", names)
            self.assertEqual(
                archive.read("logs/manager.log").decode("utf-8"),
                manager_text,
            )
            self.assertEqual(
                archive.read("logs/services/tts.log").decode("utf-8"),
                service_text,
            )
            tray_bytes = sum(
                len(archive.read(name))
                for name in names
                if name.startswith("logs/tray.log")
            )
        self.assertGreater(tray_bytes, 0)
        self.assertLessEqual(tray_bytes, 1024 * 1024)

    def test_bundle_requires_authentication(self):
        response = self.client.get("/v1/diagnostics/bundle")

        self.assertEqual(response.status_code, 401)


if __name__ == "__main__":
    unittest.main()
