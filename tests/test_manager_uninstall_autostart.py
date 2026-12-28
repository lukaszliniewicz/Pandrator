from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from unittest import mock

from pandrator_manager import autostart, daemon
from pandrator_manager import launcher as launcher_module
from pandrator_manager import tray_autostart as tray_autostart_module
from pandrator_manager.api import create_api
from pandrator_manager.application import create_application
from pandrator_manager.auth import RecoverySessionManager
from pandrator_manager.autostart import (
    START_AT_LOGIN_SETTING,
    LinuxSystemdAutostart,
    WindowsAutostart,
    read_start_at_login_preference,
)
from pandrator_manager.client import ManagerClient
from pandrator_manager.context import WorkspaceLayout
from pandrator_manager.launcher import install_stable_launcher
from pandrator_manager.launcher import main as launcher_main
from pandrator_manager.launcher_runtime import stable_launcher_path
from pandrator_manager.state import ManagerStore
from pandrator_manager.supervisor import ProcessSupervisor
from pandrator_manager.tray_autostart import (
    apply_login_start_preference,
    configure_tray_autostart,
    tray_autostart_status,
)


class _FakeRegistryKey:
    def __init__(self, values: dict[str, str] | None = None) -> None:
        self.values = values

    def __enter__(self) -> _FakeRegistryKey:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


class _FakeWinReg(ModuleType):
    HKEY_CURRENT_USER = 1
    KEY_SET_VALUE = 2
    REG_SZ = 1
    REG_DWORD = 4

    def __init__(self, values: dict[str, str] | None = None) -> None:
        super().__init__("winreg")
        self.values = dict(values or {})

    def CreateKeyEx(
        self,
        _hive: int,
        _sub_key: str,
        _reserved: int,
        _access: int,
    ) -> _FakeRegistryKey:
        return _FakeRegistryKey(self.values)

    def OpenKey(self, _hive: int, _sub_key: str, *_access: int) -> _FakeRegistryKey:
        return _FakeRegistryKey(self.values)

    def QueryValueEx(
        self,
        _key: _FakeRegistryKey,
        name: str,
    ) -> tuple[str, int]:
        try:
            return self.values[name], 1
        except KeyError as error:
            raise FileNotFoundError(name) from error

    def DeleteValue(self, _key: _FakeRegistryKey, name: str) -> None:
        try:
            del self.values[name]
        except KeyError as error:
            raise FileNotFoundError(name) from error

    def DeleteKey(self, _hive: int, _sub_key: str) -> None:
        self.values.clear()

    def SetValueEx(
        self,
        _key: _FakeRegistryKey,
        name: str,
        _reserved: int,
        _value_type: int,
        value: str,
    ) -> None:
        self.values[name] = value


class ManagerUninstallAutostartTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(
            ignore_cleanup_errors=True,
        )
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        for name in (
            "home",
            "appdata",
            "xdg-config",
            "xdg-data",
            "xdg-runtime",
        ):
            (root / name).mkdir()
        self.environment_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(root / "home"),
                "APPDATA": str(root / "appdata"),
                "XDG_CONFIG_HOME": str(root / "xdg-config"),
                "XDG_DATA_HOME": str(root / "xdg-data"),
                "XDG_RUNTIME_DIR": str(root / "xdg-runtime"),
            },
        )
        self.environment_patch.start()
        self.addCleanup(self.environment_patch.stop)
        for key in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_RUNTIME_DIR"):
            self.assertTrue(
                Path(os.environ[key]).resolve().is_relative_to(root.resolve()),
                f"{key} is not temporary",
            )
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.layout = WorkspaceLayout.from_value(self.workspace)

    def _tray_suffix(self) -> str:
        return hashlib.sha256(
            str(self.layout.workspace).encode("utf-8"),
        ).hexdigest()[:10]

    def test_linux_removes_only_workspace_file_and_is_idempotent(self) -> None:
        config_home = Path(os.environ["XDG_CONFIG_HOME"])
        autostart = config_home / "autostart"
        expected = autostart / f"pandrator-tray-{self._tray_suffix()}.desktop"
        unrelated = autostart / "unrelated.desktop"

        with (
            mock.patch.object(tray_autostart_module.sys, "platform", "linux"),
            mock.patch.object(
                tray_autostart_module,
                "_tray_command",
                return_value=("python", "-m", "pandrator_manager.tray"),
            ),
        ):
            created = configure_tray_autostart(self.layout, enabled=True)
            self.assertEqual(created, expected)
            unrelated.write_text("leave me", encoding="utf-8")

            removed = configure_tray_autostart(self.layout, enabled=False)
            repeated = configure_tray_autostart(self.layout, enabled=False)

        self.assertEqual(removed, expected)
        self.assertEqual(repeated, expected)
        self.assertFalse(expected.exists())
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "leave me")

    def test_windows_removes_only_workspace_value_and_legacy_file(self) -> None:
        suffix = self._tray_suffix()
        value_name = f"PandratorTray-{suffix}"
        foreign_value = "AnotherProduct"
        registry = _FakeWinReg(
            {
                value_name: '"C:\\Pandrator\\manager.exe" tray',
                foreign_value: '"C:\\Other\\manager.exe"',
            },
        )
        startup = (
            Path(os.environ["APPDATA"])
            / "Microsoft"
            / "Windows"
            / "Start Menu"
            / "Programs"
            / "Startup"
        )
        matching_file = startup / f"PandratorTray-{suffix}.cmd"
        unrelated_file = startup / "unrelated.cmd"
        startup.mkdir(parents=True)
        matching_file.write_text("owned", encoding="utf-8")
        unrelated_file.write_text("leave me", encoding="utf-8")

        with (
            mock.patch.object(tray_autostart_module.sys, "platform", "win32"),
            mock.patch.dict(sys.modules, {"winreg": registry}),
        ):
            result = configure_tray_autostart(self.layout, enabled=False)
            repeated = configure_tray_autostart(self.layout, enabled=False)

        expected_location = f"HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run\\{value_name}"
        self.assertEqual(result, expected_location)
        self.assertEqual(repeated, expected_location)
        self.assertEqual(registry.values, {foreign_value: '"C:\\Other\\manager.exe"'})
        self.assertFalse(matching_file.exists())
        self.assertEqual(unrelated_file.read_text(encoding="utf-8"), "leave me")


    def test_linux_unit_is_oneshot_and_rewritten_when_it_differs(self):
        unit_directory = Path(self.temporary.name) / "units"
        adapter = LinuxSystemdAutostart(
            self.layout,
            unit_directory=unit_directory,
            systemctl="/fixture/systemctl",
        )
        adapter.install(activate=False)
        content = adapter.path.read_text(encoding="utf-8")
        self.assertIn("Type=oneshot", content)
        self.assertIn("RemainAfterExit=yes", content)
        self.assertIn("KillMode=process", content)
        self.assertNotIn("Restart=", content)
        self.assertNotIn("Type=simple", content)

        adapter.path.write_text(
            "[Unit]\nDescription=Pandrator Manager\n\n"
            "[Service]\nType=simple\nExecStart=/old\n"
            "Restart=on-failure\nRestartSec=3\n",
            encoding="utf-8",
        )
        with mock.patch.object(
            adapter,
            "_systemctl",
            side_effect=AssertionError("systemctl was called"),
        ):
            self.assertTrue(adapter.refresh_existing())
            self.assertFalse(adapter.refresh_existing())
        self.assertEqual(content, adapter.path.read_text(encoding="utf-8"))

        adapter.path.unlink()
        self.assertFalse(adapter.refresh_existing())
        self.assertFalse(adapter.path.exists())

    @unittest.skipIf(os.name == "nt", "the login entry of Linux")
    def test_linux_unit_quotes_a_workspace_with_spaces(self):
        workspace = Path(self.temporary.name) / "My Books"
        workspace.mkdir()
        layout = WorkspaceLayout.from_value(workspace)
        adapter = LinuxSystemdAutostart(
            layout,
            unit_directory=Path(self.temporary.name) / "units",
            systemctl="/fixture/systemctl",
        )
        content = adapter._unit_content()
        self.assertIn(f'"{layout.workspace}"', content)
        self.assertIn('"start-manager"', content)

    @unittest.skipIf(os.name == "nt", "the login entry of Linux")
    def test_linux_unit_does_not_read_a_folder_name_as_a_variable(self):
        workspace = Path(self.temporary.name) / "50% ca$h"
        workspace.mkdir()
        adapter = LinuxSystemdAutostart(
            WorkspaceLayout.from_value(workspace),
            unit_directory=Path(self.temporary.name) / "units",
            systemctl="/fixture/systemctl",
        )
        with mock.patch.object(
            autostart,
            "_manager_start_command",
            return_value=[
                f"{workspace}/pandrator-manager",
                "--workspace",
                str(workspace),
                "start-manager",
            ],
        ):
            content = adapter._unit_content()
        # systemd takes the program's path as it is, and expands the arguments.
        self.assertIn('/50%% ca$h/pandrator-manager" "--workspace"', content)
        self.assertIn('/50%% ca$$h" "start-manager"', content)

    def test_daemon_start_rewrites_the_existing_autostart_entry(self):
        adapter = mock.Mock()
        with (
            mock.patch.object(daemon, "refresh_stable_launcher"),
            mock.patch.object(daemon, "cleanup_manager_helpers"),
            mock.patch.object(daemon, "pending_handoffs", return_value=()),
            mock.patch.object(daemon, "autostart_adapter", return_value=adapter),
            mock.patch.object(
                daemon,
                "ManagerInstanceLock",
                side_effect=RuntimeError("far enough"),
            ),
            self.assertRaisesRegex(RuntimeError, "far enough"),
        ):
            daemon.run_daemon(self.layout.workspace)
        adapter.refresh_existing.assert_called_once_with()

    def test_windows_manager_autostart_uses_the_run_key_and_retires_batch_file(self):
        workspace = Path(self.temporary.name) / "Łukasz" / "My Work"
        workspace.mkdir(parents=True)
        layout = WorkspaceLayout.from_value(workspace)
        startup = Path(self.temporary.name) / "startup"
        startup.mkdir()
        registry = _FakeWinReg()
        adapter = WindowsAutostart(layout, startup_directory=startup)
        adapter.legacy_path.write_text("@echo off\n", encoding="utf-8")
        with mock.patch.dict(sys.modules, {"winreg": registry}):
            self.assertTrue(adapter.status().installed)
            self.assertTrue(adapter.refresh_existing())
            self.assertFalse(adapter.legacy_path.exists())
            command = registry.values[adapter.value_name]
            self.assertIn("start-manager", command)
            self.assertIn("Łukasz", command)
            self.assertFalse(adapter.refresh_existing())
            self.assertFalse(adapter.remove().installed)
        self.assertEqual({}, registry.values)
        self.assertTrue(adapter.path.startswith("HKCU\\"))

    def test_windows_tray_autostart_run_value_is_shared_and_list2cmdline_quoted(self):
        registry = _FakeWinReg()
        with (
            mock.patch.object(tray_autostart_module.sys, "platform", "win32"),
            mock.patch.dict(sys.modules, {"winreg": registry}),
            mock.patch.object(
                tray_autostart_module,
                "_tray_command",
                return_value=(
                    r"C:\Users\Łukasz\My Work\Pandrator\launcher.exe",
                    "tray",
                    "--workspace",
                    str(self.workspace),
                ),
            ),
        ):
            location = configure_tray_autostart(self.layout, enabled=True)
            status = tray_autostart_status(self.layout)
            self.assertTrue(status["installed"])
            self.assertEqual(location, status["path"])
            command = next(iter(registry.values.values()))
            self.assertIn("Łukasz", command)
            self.assertIn('"', command)
            configure_tray_autostart(self.layout, enabled=False)
            self.assertFalse(tray_autostart_status(self.layout)["installed"])
            # The batch file of an older version starts the tray as well.
            batch = tray_autostart_module._tray_autostart_path(self.layout)
            batch.parent.mkdir(parents=True, exist_ok=True)
            batch.write_text("@echo off", encoding="utf-8")
            self.assertTrue(tray_autostart_status(self.layout)["installed"])
            configure_tray_autostart(self.layout, enabled=False)
            self.assertFalse(tray_autostart_status(self.layout)["installed"])

    def test_the_tray_entry_loads_in_glib_with_special_characters(self):
        if not Path("/usr/bin/python3").is_file():
            self.skipTest("no system Python")
        workspace = Path(self.temporary.name) / 'My "Books" 100%' / "workspace"
        workspace.mkdir(parents=True)
        layout = WorkspaceLayout.from_value(workspace)
        with (
            mock.patch.object(tray_autostart_module.sys, "platform", "linux"),
            mock.patch.object(
                tray_autostart_module,
                "_tray_command",
                return_value=(
                    "/usr/bin/echo",
                    "tray",
                    "--workspace",
                    str(layout.workspace),
                ),
            ),
        ):
            path = configure_tray_autostart(layout, enabled=True)
        content = path.read_text(encoding="utf-8")
        self.assertIn("100%%", content)
        self.assertIn('\\\\"Books\\\\"', content)
        script = (
            "import gi\n"
            "gi.require_version('Gio', '2.0')\n"
            "try:\n"
            "    from gi.repository import GioUnix as Gio\n"
            "except ImportError:\n"
            "    from gi.repository import Gio\n"
            "import sys\n"
            "info = Gio.DesktopAppInfo.new_from_filename(sys.argv[1])\n"
            "print(info.get_commandline() if info else '')\n"
        )
        completed = subprocess.run(
            ["/usr/bin/python3", "-c", script, str(path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode == 1 and "No module named 'gi'" in completed.stderr:
            self.skipTest("system Python has no GLib bindings")
        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assertIn("/usr/bin/echo", completed.stdout)

    def test_login_start_preference_defaults_off_for_new_and_keeps_for_existing(self):
        with mock.patch.object(tray_autostart_module.sys, "platform", "linux"):
            entry = configure_tray_autostart(self.layout, enabled=True)
            self.assertTrue(Path(entry).is_file())
            self.assertIsNone(
                apply_login_start_preference(
                    self.layout, first_installation=False
                )
            )
            self.assertTrue(Path(entry).is_file())
            self.assertFalse(
                apply_login_start_preference(
                    self.layout, first_installation=True
                )
            )
            self.assertFalse(Path(entry).exists())

            store = ManagerStore(self.layout.database)
            store.save_setting(START_AT_LOGIN_SETTING, True)
            self.assertTrue(
                apply_login_start_preference(
                    self.layout, first_installation=False
                )
            )
            self.assertTrue(Path(entry).is_file())
            store.save_setting(START_AT_LOGIN_SETTING, False)
            self.assertFalse(
                apply_login_start_preference(
                    self.layout, first_installation=False
                )
            )
            self.assertFalse(Path(entry).exists())

    @unittest.skipIf(os.name == "nt", "the login entry of Linux")
    def test_switch_off_stays_off_after_setup_runs_again(self):
        workspace = Path(self.temporary.name) / "switch-off"
        workspace.mkdir()
        layout = WorkspaceLayout.from_value(workspace)
        old_source = Path(self.temporary.name) / "launcher-old"
        old_source.write_bytes(b"old launcher")
        new_source = Path(self.temporary.name) / "launcher-new"
        new_source.write_bytes(b"new launcher")
        with mock.patch(
            "pandrator_manager.launcher_runtime.__version__", "0.9.41"
        ):
            install_stable_launcher(layout, source=old_source)
        store = ManagerStore(layout.database)
        store.save_setting(START_AT_LOGIN_SETTING, False)
        with mock.patch.object(tray_autostart_module.sys, "platform", "linux"):
            entry = configure_tray_autostart(layout, enabled=True)
        self.assertTrue(Path(entry).is_file())
        client = mock.Mock()
        client.recovery_url.return_value = "http://127.0.0.1:8098/recovery"
        with (
            mock.patch.object(launcher_module, "__version__", "0.9.42"),
            mock.patch(
                "pandrator_manager.launcher_runtime.__version__", "0.9.42"
            ),
            mock.patch.object(sys, "frozen", True, create=True),
            mock.patch.object(sys, "executable", str(new_source)),
            mock.patch(
                "pandrator_manager.tray.desktop_session_available",
                return_value=False,
            ),
            mock.patch.object(ManagerClient, "stop_older", return_value=None),
            mock.patch.object(
                ManagerClient, "ensure_running", return_value=client
            ),
            mock.patch(
                "pandrator_manager.launcher.open_desktop_url", return_value=False
            ),
            mock.patch("builtins.print"),
        ):
            code = launcher_main(
                [
                    "setup",
                    "--workspace",
                    str(workspace),
                    "--no-open",
                ]
            )
        self.assertEqual(0, code)
        self.assertEqual(
            new_source.read_bytes(),
            stable_launcher_path(layout).read_bytes(),
        )
        self.assertFalse(Path(entry).exists())
        self.assertIs(False, read_start_at_login_preference(layout))

    def test_a_login_entry_that_stays_is_not_called_switched_off(self):
        application = create_application(self.workspace)
        application.instance_id = "api-test"
        secret = "s" * 43
        client = create_api(
            application,
            ProcessSupervisor(
                application.context, application.store, manager_instance_id="api-test"
            ),
            client_secret=secret,
            recovery_sessions=RecoverySessionManager(store=application.store),
        ).test_client()
        auth = {"Authorization": f"Bearer {secret}"}
        with mock.patch.object(tray_autostart_module.sys, "platform", "linux"):
            client.put(
                "/v1/autostart",
                headers={**auth, "Idempotency-Key": "on"},
                json={"enabled": True},
            )
            with mock.patch.object(
                tray_autostart_module.Path, "unlink", side_effect=PermissionError("kept")
            ):
                refused = client.put(
                    "/v1/autostart",
                    headers={**auth, "Idempotency-Key": "off"},
                    json={"enabled": False},
                )
            self.assertEqual(409, refused.status_code)
            self.assertIn("kept", refused.get_json()["error"]["message"])
            state = client.get("/v1/autostart", headers=auth).get_json()
            self.assertTrue(state["enabled"])
            self.assertTrue(state["stored"])

    def test_only_an_idle_manager_closes_when_asked_politely(self):
        application = create_application(self.workspace)
        application.instance_id = "api-test"
        secret = "s" * 43
        closed = mock.Mock()
        client = create_api(
            application,
            ProcessSupervisor(
                application.context, application.store, manager_instance_id="api-test"
            ),
            client_secret=secret,
            recovery_sessions=RecoverySessionManager(store=application.store),
            shutdown_callback=closed,
        ).test_client()

        def ask(key: str):
            return client.post(
                "/v1/runtime/stop-manager",
                headers={"Authorization": f"Bearer {secret}", "Idempotency-Key": key},
                json={"only_when_idle": True},
            ).status_code

        with mock.patch.object(
            application.store, "list_operations", return_value=[mock.Mock()]
        ):
            self.assertEqual(409, ask("busy"))
        closed.assert_not_called()
        self.assertEqual(200, ask("idle"))
        closed.assert_called_once_with()

    def test_windows_says_when_it_keeps_a_login_entry(self):
        registry = mock.MagicMock()
        with mock.patch.dict(sys.modules, {"winreg": registry}):
            registry.DeleteValue.side_effect = FileNotFoundError()
            autostart.delete_windows_run_value("Pandrator")
            registry.DeleteValue.side_effect = PermissionError("policy")
            with self.assertRaises(PermissionError):
                autostart.delete_windows_run_value("Pandrator")

    def test_the_autostart_route_keeps_the_value_when_nothing_is_sent(self):
        application = create_application(self.workspace)
        application.instance_id = "api-test"
        supervisor = ProcessSupervisor(
            application.context,
            application.store,
            manager_instance_id="api-test",
        )
        secret = "s" * 43
        api = create_api(
            application,
            supervisor,
            client_secret=secret,
            recovery_sessions=RecoverySessionManager(
                store=application.store
            ),
        )
        client = api.test_client()
        auth = {"Authorization": f"Bearer {secret}"}
        with mock.patch.object(tray_autostart_module.sys, "platform", "linux"):
            first = client.get("/v1/autostart", headers=auth)
            self.assertEqual(200, first.status_code)
            self.assertEqual(
                {
                    "enabled": False,
                    "stored": None,
                    "installed": False,
                    "supported": True,
                    "path": str(
                        tray_autostart_module._tray_autostart_path(
                            application.context.layout
                        )
                    ),
                },
                first.get_json(),
            )
            kept = client.put(
                "/v1/autostart",
                headers={**auth, "Idempotency-Key": "keep-one"},
                json={},
            )
            self.assertEqual(200, kept.status_code)
            self.assertFalse(kept.get_json()["enabled"])
            self.assertIsNone(kept.get_json()["stored"])
            enabled = client.put(
                "/v1/autostart",
                headers={**auth, "Idempotency-Key": "enable-one"},
                json={"enabled": True},
            )
            self.assertEqual(200, enabled.status_code)
            payload = enabled.get_json()
            self.assertTrue(payload["enabled"])
            self.assertTrue(payload["stored"])
            self.assertTrue(payload["installed"])
            self.assertTrue(Path(payload["path"]).is_file())
            kept_on = client.put(
                "/v1/autostart",
                headers={**auth, "Idempotency-Key": "keep-two"},
                json={},
            )
            self.assertTrue(kept_on.get_json()["enabled"])
            disabled = client.put(
                "/v1/autostart",
                headers={**auth, "Idempotency-Key": "disable-one"},
                json={"enabled": False},
            )
            self.assertFalse(disabled.get_json()["enabled"])
            self.assertIs(False, disabled.get_json()["stored"])
            self.assertFalse(Path(payload["path"]).exists())
        self.assertIs(
            False,
            read_start_at_login_preference(application.context.layout),
        )


    @unittest.skipIf(os.name == "nt", "the login entry of Linux")
    def test_doctor_accepts_start_at_login_off_and_warns_when_enabled_but_missing(self):
        application = create_application(self.workspace)
        report = application.doctor()
        check = next(
            item for item in report.checks if item.id == "integration.autostart"
        )
        self.assertEqual("pass", check.status)
        self.assertIn("does not start", check.message)
        self.assertIs(False, check.details["start_at_login"])

        application.store.save_setting(START_AT_LOGIN_SETTING, True)
        report = application.doctor()
        check = next(
            item for item in report.checks if item.id == "integration.autostart"
        )
        self.assertEqual("warning", check.status)
        self.assertTrue(check.repairable)

        # A systemd unit that is there but not enabled starts nothing either.
        unit = autostart.AutostartStatus(
            supported=True, installed=True, path="unit", enabled=False
        )
        with mock.patch(
            "pandrator_manager.doctor.autostart_adapter",
            return_value=mock.Mock(status=mock.Mock(return_value=unit)),
        ):
            check = next(
                item
                for item in application.doctor().checks
                if item.id == "integration.autostart"
            )
        self.assertEqual("warning", check.status)

        with mock.patch.object(tray_autostart_module.sys, "platform", "linux"):
            configure_tray_autostart(application.context.layout, enabled=True)
        report = application.doctor()
        check = next(
            item for item in report.checks if item.id == "integration.autostart"
        )
        self.assertEqual("pass", check.status)
        self.assertIn("starts when you log in", check.message)


if __name__ == "__main__":
    unittest.main()
