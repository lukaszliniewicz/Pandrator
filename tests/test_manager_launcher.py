import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import psutil

from pandrator_manager import __version__, daemon, launcher_runtime, tray_lifecycle
from pandrator_manager import launcher as launcher_module
from pandrator_manager import uninstall as uninstall_module
from pandrator_manager.autostart import LinuxSystemdAutostart, WindowsAutostart
from pandrator_manager.client import ManagerClient, ProductUninstalled
from pandrator_manager.context import WorkspaceLayout
from pandrator_manager.errors import ManagerError
from pandrator_manager.file_lock import FileLock
from pandrator_manager.launcher import (
    LauncherRuntime,
    _installed_launcher_workspace,
    _parser,
    deployment_endpoint,
    external_cleanup_runtime,
    install_stable_launcher,
    installed_launcher,
    launcher_metadata_path,
    launcher_settings_directory,
    main,
    resolve_launcher_workspace,
    runtime_command,
    stable_launcher_path,
    stage_cleanup_launcher,
)
from pandrator_manager.launcher_runtime import refresh_stable_launcher
from pandrator_manager.network import AccessMode, EndpointExposure
from pandrator_manager.releases import handoff as handoff_module
from pandrator_manager.tray_lifecycle import tray_process_running
from pandrator_manager.workspace_selection import (
    WINDOWS_FOLDER_PROMPT,
    WorkspaceSelectionUnavailable,
    _desktop_command,
    _select_windows_directory,
    default_workspace,
    launcher_settings_path,
    legacy_launcher_settings_path,
    load_remembered_workspace,
    remember_workspace,
    select_workspace_directory,
)

_MODULE_ENV = None
_MODULE_ENV_TEMP = None
# What a test forgets to replace must not reach this computer's own Pandrator.
_MODULE_GUARDS = (
    mock.patch(
        "pandrator_manager.tray.launch_tray_background",
        return_value=(False, "no tray in a test"),
    ),
    mock.patch(
        "pandrator_manager.desktop_entry.WINDOWS_UNINSTALL_KEY",
        r"Software\Pandrator tests\Uninstall",
    ),
)


def setUpModule() -> None:
    global _MODULE_ENV, _MODULE_ENV_TEMP
    _MODULE_ENV_TEMP = tempfile.TemporaryDirectory()
    root = Path(_MODULE_ENV_TEMP.name)
    for name in ("home", "config", "data", "runtime", "appdata", "localappdata"):
        (root / name).mkdir()
    _MODULE_ENV = mock.patch.dict(
        os.environ,
        {
            "HOME": str(root / "home"),
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_DATA_HOME": str(root / "data"),
            "XDG_RUNTIME_DIR": str(root / "runtime"),
            "APPDATA": str(root / "appdata"),
            "LOCALAPPDATA": str(root / "localappdata"),
        },
    )
    _MODULE_ENV.start()
    for guard in _MODULE_GUARDS:
        guard.start()


def tearDownModule() -> None:
    for guard in _MODULE_GUARDS:
        guard.stop()
    if _MODULE_ENV is not None:
        _MODULE_ENV.stop()
    if _MODULE_ENV_TEMP is not None:
        _MODULE_ENV_TEMP.cleanup()


def test_the_packaged_program_starts_the_assistants_server(tmp_path):
    # `mcp-config` prints this command for the installed launcher.
    arguments = ["--workspace", str(tmp_path), "mcp-stdio"]
    with mock.patch("pandrator_manager.cli.main", return_value=7) as command:
        assert main(arguments) == 7
    command.assert_called_once_with(arguments)


@unittest.skipUnless(os.name == "nt", "a program without a console is a Windows matter")
def test_the_assistants_messages_pass_through_a_program_without_a_console(tmp_path):
    server = tmp_path / "server.py"
    server.write_text(
        "import sys\nprint('heard ' + sys.stdin.readline().strip(), flush=True)\n",
        encoding="utf-8",
    )
    script = tmp_path / "manager.py"
    script.write_text(
        "import subprocess, sys\n"
        "from pathlib import Path\n"
        "from unittest import mock\n"
        "from pandrator_manager import cli\n"
        "from pandrator_manager.context import WorkspaceLayout\n"
        "real = subprocess.Popen\n"
        f"start = lambda command, **options: real([{sys.executable!r}, {str(server)!r}], **options)\n"
        "with mock.patch.object(cli, '_mcp_stdio_unavailable', return_value=None), "
        f"mock.patch.object(cli, 'application_root', return_value=Path({str(tmp_path)!r})), "
        "mock.patch.object(cli.subprocess, 'Popen', start):\n"
        f"    sys.exit(cli._run_mcp_stdio(WorkspaceLayout.from_value({str(tmp_path)!r})))\n",
        encoding="utf-8",
    )
    windowed = Path(sys.executable).with_name("pythonw.exe")
    assert windowed.is_file()
    answer = subprocess.run(
        [str(windowed), str(script)],
        input=b"hello\n",
        capture_output=True,
        timeout=60,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1])},
        check=False,
    )
    assert answer.stdout.strip() == b"heard hello", answer.stderr


class StableLauncherTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.layout = WorkspaceLayout.from_value(root / "workspace")
        self.layout.workspace.mkdir()
        suffix = ".exe" if os.name == "nt" else ""
        self.source = root / f"bootstrap{suffix}"
        self.source.write_bytes(b"pandrator native bootstrap fixture")

    def test_install_is_atomic_digest_verified_and_enables_native_cleanup(self):
        runtime = install_stable_launcher(
            self.layout,
            source=self.source,
        )

        self.assertEqual(runtime.mode, "native_launcher")
        self.assertEqual(runtime.executable, stable_launcher_path(self.layout))
        self.assertEqual(
            external_cleanup_runtime(self.layout),
            installed_launcher(self.layout, strict=True),
        )
        metadata = json.loads(
            launcher_metadata_path(self.layout).read_text(encoding="utf-8")
        )
        self.assertEqual(metadata["sha256"], runtime.sha256)
        self.assertEqual(metadata["workspace"], str(self.layout.workspace))
        self.assertEqual(
            self.layout.workspace,
            _installed_launcher_workspace(runtime.executable),
        )
        self.assertEqual(
            metadata["size_bytes"],
            stable_launcher_path(self.layout).stat().st_size,
        )
        if os.name != "nt":
            self.assertTrue(os.access(runtime.executable, os.X_OK))

    @unittest.skipUnless(os.name == "nt", "Real Windows launcher permissions")
    def test_install_and_retry_ignore_conflicting_username_environment(self):
        # Regression for #116: protection used to remove our own access before
        # the copied executable was reopened for its digest verification.
        with mock.patch.dict(os.environ, {
            "LOGNAME": "SYSTEM", "USER": "Administrator", "LNAME": "Guest",
            "USERNAME": "NotTheProcessUser", "USERDOMAIN": "NotTheDomain",
        }):
            first = install_stable_launcher(self.layout, source=self.source)
            second = install_stable_launcher(self.layout, source=self.source)
            self.assertEqual(first.sha256, second.sha256)
            self.assertEqual(self.source.read_bytes(), second.executable.read_bytes())
            self.assertEqual(second, installed_launcher(self.layout, strict=True))
            metadata = json.loads(launcher_metadata_path(self.layout).read_text(encoding="utf-8"))
            self.assertEqual(second.sha256, metadata["sha256"])

    @staticmethod
    def _windows_replace(running: set[Path]):
        """``os.replace`` as Windows does it: a running program can be moved,
        never overwritten."""

        real = os.replace

        def replace(source, target):
            if Path(target) in running:
                raise PermissionError(13, "Access is denied", str(source), 5)
            real(source, target)
            if Path(source) in running:
                running.discard(Path(source))
                running.add(Path(target))

        return replace

    def test_opening_the_same_download_again_leaves_the_running_launcher(self):
        first = install_stable_launcher(self.layout, source=self.source)
        running = {first.executable}
        with mock.patch.object(os, "replace", self._windows_replace(running)):
            before = first.executable.stat().st_mtime_ns
            again = install_stable_launcher(self.layout, source=self.source)
        self.assertEqual(first.sha256, again.sha256)
        self.assertEqual(before, again.executable.stat().st_mtime_ns)
        self.assertEqual({again.executable}, running)

    def test_a_newer_launcher_replaces_the_one_that_is_running(self):
        first = install_stable_launcher(self.layout, source=self.source)
        self.source.write_bytes(b"pandrator native bootstrap, next version")
        running = {first.executable}
        with mock.patch.object(os, "replace", self._windows_replace(running)):
            second = install_stable_launcher(self.layout, source=self.source)
        self.assertEqual(self.source.read_bytes(), second.executable.read_bytes())
        self.assertNotEqual(first.sha256, second.sha256)
        self.assertEqual(second, installed_launcher(self.layout, strict=True))
        aside = next(iter(running))
        self.assertEqual(b"pandrator native bootstrap fixture", aside.read_bytes())
        # The next install finds it no longer running and removes it.
        install_stable_launcher(self.layout, source=self.source)
        self.assertFalse(aside.exists())

    def test_an_older_launcher_does_not_replace_the_recorded_newer_one(self):
        with mock.patch.object(launcher_runtime, "__version__", "0.9.40"):
            first = install_stable_launcher(self.layout, source=self.source)
        self.source.write_bytes(b"pandrator native bootstrap, older version")
        with mock.patch.object(launcher_runtime, "__version__", "0.9.36"):
            kept = install_stable_launcher(self.layout, source=self.source)
        self.assertEqual(first, kept)
        self.assertEqual(
            b"pandrator native bootstrap fixture",
            stable_launcher_path(self.layout).read_bytes(),
        )

    def test_a_replacement_that_fails_leaves_the_old_launcher_in_place(self):
        first = install_stable_launcher(self.layout, source=self.source)
        self.source.write_bytes(b"pandrator native bootstrap, next version")
        real = os.replace

        def replace(source, target):
            if str(source).endswith(".tmp") and Path(target) == first.executable:
                raise PermissionError(13, "Access is denied", str(source), 5)
            real(source, target)

        with mock.patch.object(os, "replace", replace), self.assertRaises(PermissionError):
            install_stable_launcher(self.layout, source=self.source)
        self.assertEqual(first, installed_launcher(self.layout, strict=True))
        self.assertEqual(
            {first.executable.name, launcher_metadata_path(self.layout).name},
            {path.name for path in first.executable.parent.iterdir()},
        )

    def test_a_failed_replacement_leaves_what_another_setup_installed(self):
        first = install_stable_launcher(self.layout, source=self.source)
        self.source.write_bytes(b"pandrator native bootstrap, next version")
        real = os.replace

        def replace(source, target):
            if str(source).endswith(".tmp") and Path(target) == first.executable:
                raise PermissionError(13, "Access is denied", str(source), 5)
            real(source, target)

        def rename(source, target):
            # What Windows does when the name is taken.
            Path(target).write_bytes(b"from the other setup")
            raise FileExistsError(17, "File exists", str(source), 183, str(target))

        with (
            mock.patch.object(os, "replace", replace),
            mock.patch.object(os, "rename", rename),
            self.assertRaises(PermissionError),
        ):
            install_stable_launcher(self.layout, source=self.source)
        self.assertEqual(b"from the other setup", first.executable.read_bytes())

    def test_a_newer_packaged_manager_refreshes_an_older_launcher(self):
        with mock.patch.object(launcher_runtime, "__version__", "0.9.37"):
            first = install_stable_launcher(self.layout, source=self.source)
        self.source.write_bytes(b"pandrator native bootstrap, next version")
        with mock.patch.object(launcher_runtime, "__version__", "0.9.38"):
            refreshed = refresh_stable_launcher(self.layout, source=self.source)
        self.assertIsNotNone(refreshed)
        assert refreshed is not None
        self.assertNotEqual(first.sha256, refreshed.sha256)
        self.assertEqual(refreshed.version, "0.9.38")
        self.assertEqual(refreshed, installed_launcher(self.layout, strict=True))

    def test_a_launcher_that_still_runs_is_not_refreshed(self):
        # The helper of an update runs from it and reads its modules from the file.
        shutil.copy2(Path(sys.executable).resolve(), self.source)
        with mock.patch.object(launcher_runtime, "__version__", "0.9.38"):
            first = install_stable_launcher(self.layout, source=self.source)
        environment = {
            **os.environ,
            "PYTHONHOME": sys.base_prefix,
            "LD_LIBRARY_PATH": str(Path(sys.base_prefix) / "lib"),
            "PATH": os.pathsep.join((sys.base_prefix, os.environ.get("PATH", ""))),
        }
        helper = subprocess.Popen(
            [str(first.executable), "-S", "-c", "print('up', flush=True); input()"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env=environment,
        )
        try:
            assert helper.stdout is not None and helper.stdin is not None
            self.assertEqual(b"up", helper.stdout.readline().strip())
            newer = Path(self.temporary.name) / "newer.exe"
            newer.write_bytes(b"pandrator native bootstrap, next version")
            os.chmod(newer, 0o755)
            with mock.patch.object(launcher_runtime, "__version__", "0.9.39"):
                self.assertIsNone(refresh_stable_launcher(self.layout, source=newer))
                self.assertEqual(first, installed_launcher(self.layout, strict=True))
                helper.communicate(b"\n", timeout=30)
                # Windows may list a process for a moment after its end.
                for _attempt in range(100):
                    if refreshed := refresh_stable_launcher(self.layout, source=newer):
                        break
                    time.sleep(0.1)
                self.assertIsNotNone(refreshed)
        finally:
            helper.kill()
            helper.communicate()

    def test_a_manager_started_by_an_update_leaves_the_launcher_to_the_helper(self):
        with (
            mock.patch.object(daemon, "refresh_stable_launcher") as refresh,
            mock.patch.object(daemon, "ManagerInstanceLock", side_effect=RuntimeError("far enough")),
        ):
            for child, calls in (("operation", 0), (None, 1)):
                with self.assertRaisesRegex(RuntimeError, "far enough"):
                    daemon.run_daemon(self.layout.workspace, handoff_child=child)
                self.assertEqual(calls, refresh.call_count)

    def test_an_older_packaged_manager_leaves_a_newer_launcher_alone(self):
        with mock.patch.object(launcher_runtime, "__version__", "0.9.38"):
            first = install_stable_launcher(self.layout, source=self.source)
        self.source.write_bytes(b"pandrator native bootstrap, older version")
        with mock.patch.object(launcher_runtime, "__version__", "0.9.37"):
            self.assertIsNone(refresh_stable_launcher(self.layout, source=self.source))
        self.assertEqual(first, installed_launcher(self.layout, strict=True))
        self.assertEqual(b"pandrator native bootstrap fixture", first.executable.read_bytes())

    def test_refresh_installs_nothing_without_a_recorded_launcher_or_outside_a_package(self):
        with mock.patch.object(launcher_runtime, "__version__", "0.9.38"):
            self.assertIsNone(refresh_stable_launcher(self.layout, source=self.source))
            self.assertFalse(stable_launcher_path(self.layout).exists())
            first = install_stable_launcher(self.layout, source=self.source)
            self.source.write_bytes(b"pandrator native bootstrap, next version")
            with mock.patch.object(launcher_runtime.sys, "frozen", False, create=True):
                self.assertIsNone(refresh_stable_launcher(self.layout))
        self.assertEqual(first, installed_launcher(self.layout, strict=True))

    def test_a_launcher_that_cannot_be_replaced_does_not_stop_the_start(self):
        with mock.patch.object(launcher_runtime, "__version__", "0.9.37"):
            first = install_stable_launcher(self.layout, source=self.source)
        self.source.write_bytes(b"pandrator native bootstrap, next version")
        with (
            mock.patch.object(launcher_runtime, "__version__", "0.9.38"),
            mock.patch.object(
                launcher_runtime,
                "_replace_launcher",
                side_effect=PermissionError(13, "Access is denied"),
            ),
        ):
            self.assertIsNone(refresh_stable_launcher(self.layout, source=self.source))
        self.assertEqual(first, installed_launcher(self.layout, strict=True))

    def test_a_launcher_whose_record_cannot_be_written_is_put_back(self):
        with mock.patch.object(launcher_runtime, "__version__", "0.9.37"):
            first = install_stable_launcher(self.layout, source=self.source)
        self.source.write_bytes(b"pandrator native bootstrap, next version")
        with (
            mock.patch.object(launcher_runtime, "__version__", "0.9.38"),
            mock.patch.object(launcher_runtime, "atomic_json", side_effect=OSError("disk full")),
        ):
            self.assertIsNone(refresh_stable_launcher(self.layout, source=self.source))
        self.assertEqual(first, installed_launcher(self.layout, strict=True))
        self.assertEqual(
            {stable_launcher_path(self.layout), launcher_metadata_path(self.layout)},
            set(self.layout.bin.iterdir()),
        )

    def test_a_launcher_that_a_crash_left_without_its_record_is_put_right(self):
        with mock.patch.object(launcher_runtime, "__version__", "0.9.37"):
            install_stable_launcher(self.layout, source=self.source)
        self.source.write_bytes(b"pandrator native bootstrap, next version")
        stable_launcher_path(self.layout).write_bytes(self.source.read_bytes())
        self.assertIsNone(installed_launcher(self.layout))
        with mock.patch.object(launcher_runtime, "__version__", "0.9.38"):
            refreshed = refresh_stable_launcher(self.layout, source=self.source)
        assert refreshed is not None
        self.assertEqual(refreshed.version, "0.9.38")
        self.assertEqual(refreshed, installed_launcher(self.layout, strict=True))

    def test_a_refresh_that_was_overtaken_by_a_newer_setup_changes_nothing(self):
        with mock.patch.object(launcher_runtime, "__version__", "0.9.37"):
            install_stable_launcher(self.layout, source=self.source)
        newer = Path(self.temporary.name) / "newer.exe"
        newer.write_bytes(b"pandrator native bootstrap, newest version")
        os.chmod(newer, 0o755)
        real_lock = launcher_runtime._launcher_lock

        @contextlib.contextmanager
        def after_the_setup(layout, *, timeout):
            # The setup of 0.9.39 finishes while this refresh of 0.9.38 waits.
            with (
                mock.patch.object(launcher_runtime, "_launcher_lock", real_lock),
                mock.patch.object(launcher_runtime, "__version__", "0.9.39"),
            ):
                install_stable_launcher(layout, source=newer)
            with real_lock(layout, timeout=timeout):
                yield

        with (
            mock.patch.object(launcher_runtime, "__version__", "0.9.38"),
            mock.patch.object(launcher_runtime, "_launcher_lock", after_the_setup),
        ):
            self.assertIsNone(refresh_stable_launcher(self.layout, source=self.source))
        installed = installed_launcher(self.layout, strict=True)
        assert installed is not None
        self.assertEqual(installed.version, "0.9.39")

    def test_a_start_does_not_wait_long_for_a_setup_that_installs(self):
        with mock.patch.object(launcher_runtime, "__version__", "0.9.37"):
            first = install_stable_launcher(self.layout, source=self.source)
        self.source.write_bytes(b"pandrator native bootstrap, next version")
        setup = FileLock(self.layout.bin / ".launcher.lock")
        self.assertTrue(setup.acquire())
        self.addCleanup(setup.release)
        started = time.monotonic()
        with (
            mock.patch.object(launcher_runtime, "__version__", "0.9.38"),
            mock.patch.object(launcher_runtime, "_REFRESH_LOCK_SECONDS", 0.2),
        ):
            self.assertIsNone(refresh_stable_launcher(self.layout, source=self.source))
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(first, installed_launcher(self.layout, strict=True))

    def test_an_unreadable_launcher_record_does_not_stop_the_start(self):
        with mock.patch.object(launcher_runtime, "__version__", "0.9.37"):
            install_stable_launcher(self.layout, source=self.source)
        metadata = launcher_metadata_path(self.layout)
        metadata.unlink()
        metadata.mkdir()
        self.source.write_bytes(b"pandrator native bootstrap, next version")
        with mock.patch.object(launcher_runtime, "__version__", "0.9.38"):
            self.assertIsNone(refresh_stable_launcher(self.layout, source=self.source))

    def test_what_the_packaged_launcher_starts_unpacks_its_own_files(self):
        with (
            mock.patch.dict(os.environ),
            mock.patch.object(sys, "frozen", True, create=True),
            mock.patch("pandrator_manager.daemon.run_daemon", return_value=0),
        ):
            main(["daemon", "--workspace", str(self.layout.workspace)])
            self.assertEqual("1", os.environ.get("PYINSTALLER_RESET_ENVIRONMENT"))

    def test_help_lists_only_public_launcher_commands(self):
        help_text = _parser().format_help()

        self.assertIn("{setup,open,start,tray,self-check}", help_text)
        self.assertIn("Install this native launcher", help_text)
        self.assertNotIn("==SUPPRESS==", help_text)
        for internal_command in ("daemon", "handoff", "uninstall", "probe"):
            self.assertNotIn(f"    {internal_command}", help_text)

    def test_windowed_launcher_can_write_self_check_without_stdout(self):
        result_path = Path(self.temporary.name) / "self-check.json"
        with mock.patch.object(sys, "stdout", None):
            result = main(
                [
                    "self-check",
                    "--result-file",
                    str(result_path),
                ]
            )

        self.assertEqual(0, result)
        report = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertTrue(report["ok"])
        self.assertEqual("pandrator-manager-launcher", report["service"])

    def test_corrupt_installed_launcher_fails_closed(self):
        install_stable_launcher(self.layout, source=self.source)
        stable_launcher_path(self.layout).write_bytes(b"tampered")

        with self.assertRaises(ManagerError) as raised:
            installed_launcher(self.layout, strict=True)
        self.assertEqual(raised.exception.code, "invalid_stable_launcher")

    def test_cleanup_copy_and_commands_are_operation_specific(self):
        installed = install_stable_launcher(
            self.layout,
            source=self.source,
        )
        external = self.layout.workspace / "control" / (
            "operation.cleanup.exe"
            if os.name == "nt"
            else "operation.cleanup"
        )
        staged = stage_cleanup_launcher(installed, external)

        self.assertEqual(staged.sha256, installed.sha256)
        self.assertEqual(external.read_bytes(), self.source.read_bytes())
        self.assertEqual(
            runtime_command(
                staged,
                action="uninstall",
                workspace=self.layout.workspace,
                operation_id="operation",
            ),
            [
                str(external.resolve()),
                "uninstall",
                "--workspace",
                str(self.layout.workspace),
                "--operation-id",
                "operation",
            ],
        )
        python = LauncherRuntime(
            mode="python",
            executable=Path("/qualified/python"),
        )
        self.assertEqual(
            runtime_command(
                python,
                action="handoff",
                workspace=self.layout.workspace,
                operation_id="operation",
            )[1:3],
            ["-m", "pandrator_manager.releases.handoff"],
        )

    def test_a_newer_packaged_manager_is_its_own_cleanup_runtime(self):
        with mock.patch.object(launcher_runtime, "__version__", "0.9.37"):
            install_stable_launcher(self.layout, source=self.source)
        running = self.layout.manager_versions / "0.9.38" / "runtime" / launcher_runtime.launcher_filename()
        running.parent.mkdir(parents=True)
        running.write_bytes(b"packaged manager runtime, next version")
        with (
            mock.patch.object(launcher_runtime.sys, "frozen", True, create=True),
            mock.patch.object(launcher_runtime, "__version__", "0.9.38"),
            mock.patch.object(
                launcher_runtime, "current_runtime_executable", return_value=running
            ),
        ):
            runtime = external_cleanup_runtime(self.layout)
        assert runtime is not None
        self.assertEqual(runtime.mode, "native_launcher")
        self.assertEqual(runtime.executable, running.resolve(strict=True))
        self.assertEqual(runtime.sha256, launcher_runtime._sha256(running))
        self.assertEqual(runtime.version, "0.9.38")
        external = Path(self.temporary.name).resolve() / "cleanup-copy"
        staged = stage_cleanup_launcher(runtime, external)
        self.assertEqual(external.read_bytes(), running.read_bytes())
        self.assertEqual(staged.executable, external.resolve())

    def test_an_older_packaged_manager_keeps_the_installed_launcher_for_cleanup(self):
        with mock.patch.object(launcher_runtime, "__version__", "0.9.38"):
            installed = install_stable_launcher(self.layout, source=self.source)
        running = self.layout.manager_versions / "0.9.37" / "runtime" / launcher_runtime.launcher_filename()
        running.parent.mkdir(parents=True)
        running.write_bytes(b"packaged manager runtime, older version")
        with (
            mock.patch.object(launcher_runtime.sys, "frozen", True, create=True),
            mock.patch.object(launcher_runtime, "__version__", "0.9.37"),
            mock.patch.object(
                launcher_runtime, "current_runtime_executable", return_value=running
            ),
        ):
            runtime = external_cleanup_runtime(self.layout)
        self.assertEqual(runtime, installed)

    def test_a_python_runtime_inside_the_installation_is_still_refused(self):
        running = self.layout.manager_versions / "0.9.37" / "runtime" / "python"
        running.parent.mkdir(parents=True)
        running.write_bytes(b"python runtime")
        with (
            mock.patch.object(launcher_runtime, "current_runtime_executable", return_value=running),
        ):
            self.assertIsNone(external_cleanup_runtime(self.layout))

    def test_old_update_helpers_are_removed_on_a_normal_start_and_leftovers_ignored(self):
        helpers = handoff_module.manager_helpers_root(self.layout)
        for name in ("one", "two"):
            (helpers / name).mkdir(parents=True)
            (helpers / name / "launcher").write_bytes(b"helper")
        real_rmtree = shutil.rmtree

        def rmtree(path, *args, **kwargs):
            if Path(path).name == "one":
                raise OSError("in use")
            return real_rmtree(path, *args, **kwargs)

        with mock.patch.object(handoff_module.shutil, "rmtree", side_effect=rmtree):
            handoff_module.cleanup_manager_helpers(self.layout)
        self.assertTrue((helpers / "one").is_dir())
        self.assertFalse((helpers / "two").exists())

        handoff_module.cleanup_manager_helpers(self.layout)
        self.assertFalse(helpers.exists())

    def test_daemon_removes_old_update_helpers_only_on_a_normal_start_without_handoff(self):
        with (
            mock.patch.object(daemon, "refresh_stable_launcher"),
            mock.patch.object(daemon, "cleanup_manager_helpers") as cleanup,
            mock.patch.object(daemon, "pending_handoffs", return_value=()),
            mock.patch.object(daemon, "ManagerInstanceLock", side_effect=RuntimeError("far enough")),
        ):
            for child, calls in ((None, 1), ("operation", 0)):
                cleanup.reset_mock()
                with self.assertRaisesRegex(RuntimeError, "far enough"):
                    daemon.run_daemon(self.layout.workspace, handoff_child=child)
                self.assertEqual(calls, cleanup.call_count)
        with (
            mock.patch.object(daemon, "pending_handoffs", return_value=("pending",)),
            mock.patch.object(daemon, "run_handoff", return_value=0),
            mock.patch.object(daemon, "cleanup_manager_helpers") as cleanup,
        ):
            self.assertEqual(daemon.run_daemon(self.layout.workspace), 0)
        cleanup.assert_not_called()

    def test_autostart_targets_the_stable_launcher_when_installed(self):
        installed = install_stable_launcher(
            self.layout,
            source=self.source,
        )
        integrations = Path(self.temporary.name) / "integrations"

        class _Key:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

        class _Registry:
            HKEY_CURRENT_USER = 1
            KEY_SET_VALUE = 2
            REG_SZ = 1
            REG_DWORD = 4

            def __init__(self):
                self.values = {}

            def CreateKeyEx(self, *_args):
                return _Key()

            def SetValueEx(self, _key, name, _reserved, _kind, value):
                self.values[name] = value

            def DeleteValue(self, _key, name):
                self.values.pop(name, None)

            def OpenKey(self, *_args):
                return _Key()

            def QueryValueEx(self, _key, name):
                if name not in self.values:
                    raise FileNotFoundError(name)
                return self.values[name], 1

        registry = _Registry()
        with mock.patch.dict(sys.modules, {"winreg": registry}):
            windows = WindowsAutostart(
                self.layout,
                startup_directory=integrations / "startup",
            )
            windows.install()
        windows_text = next(iter(registry.values.values()))
        self.assertIn(str(installed.executable), windows_text)
        self.assertIn(" start ", windows_text)
        self.assertNotIn("pandrator_manager.cli", windows_text)

        linux = LinuxSystemdAutostart(
            self.layout,
            unit_directory=integrations / "systemd",
            systemctl="systemctl",
        )
        linux.install(activate=False)
        linux_text = linux.path.read_text(encoding="utf-8")
        self.assertIn(
            str(installed.executable).replace("\\", "\\\\"),
            linux_text,
        )
        self.assertIn('"start"', linux_text)
        self.assertNotIn("pandrator_manager.cli", linux_text)

    def test_remote_setup_profiles_are_explicit_and_proxy_aware(self):
        local = EndpointExposure(port=8097)
        private = deployment_endpoint(
            "http://gpu-box.local:8097",
            local,
            bind_host="0.0.0.0",
            configured_port=None,
            default_port=8097,
            trusted_proxy_hops=1,
            allow_insecure_private_network=True,
        )
        self.assertEqual(AccessMode.PRIVATE_NETWORK, private.mode)
        self.assertEqual(8097, private.port)
        self.assertEqual(0, private.proxy_hops)

        proxied = deployment_endpoint(
            "https://pandrator.example",
            local,
            bind_host=None,
            configured_port=18097,
            default_port=8097,
            trusted_proxy_hops=2,
            allow_insecure_private_network=False,
        )
        self.assertEqual(AccessMode.HTTPS_PROXY, proxied.mode)
        self.assertEqual("127.0.0.1", proxied.bind_host)
        self.assertEqual(18097, proxied.port)
        self.assertEqual(2, proxied.proxy_hops)

        with self.assertRaisesRegex(ValueError, "requires"):
            deployment_endpoint(
                "http://gpu-box.local:8097",
                local,
                bind_host="0.0.0.0",
                configured_port=None,
                default_port=8097,
                trusted_proxy_hops=1,
                allow_insecure_private_network=False,
            )
        with self.assertRaisesRegex(ValueError, "must match"):
            deployment_endpoint(
                "http://gpu-box.local:8097",
                local,
                bind_host="0.0.0.0",
                configured_port=8098,
                default_port=8097,
                trusted_proxy_hops=1,
                allow_insecure_private_network=True,
            )

    def test_headless_setup_prints_a_recovery_link_without_opening_browser(self):
        client = mock.Mock()
        client.recovery_url.return_value = (
            "https://setup.example/recovery#token=one-use"
        )
        runtime = LauncherRuntime(
            mode="native_launcher",
            executable=self.source,
            sha256="a" * 64,
        )
        with (
            mock.patch(
                "pandrator_manager.launcher.install_stable_launcher",
                return_value=runtime,
            ),
            mock.patch(
                "pandrator_manager.client.ManagerClient.ensure_running",
                return_value=client,
            ),
            mock.patch(
                "pandrator_manager.client.ManagerClient.stop_older",
                return_value=None,
            ) as stop_older,
            mock.patch(
                "pandrator_manager.launcher.remember_workspace",
                return_value=Path(self.temporary.name) / "manager-launcher.json",
            ) as remember,
            mock.patch("pandrator_manager.launcher.open_desktop_url") as browser,
            mock.patch.object(sys, "frozen", True, create=True),
            mock.patch(
                "pandrator_manager.tray.configure_tray_autostart",
            ),
            mock.patch(
                "pandrator_manager.tray.launch_tray_background",
            ) as launch_tray,
        ):
            result = main(
                [
                    "setup",
                    "--workspace",
                    str(self.layout.workspace),
                    "--no-open",
                ]
            )

        self.assertEqual(0, result)
        stop_older.assert_called_once_with(self.layout.workspace, than=__version__)
        client.recovery_url.assert_called_once_with()
        browser.assert_not_called()
        remember.assert_called_once_with(self.layout.workspace)
        launch_tray.assert_not_called()

    def _setup_patches(self, *, stop, install, launch):
        client = mock.Mock()
        client.recovery_url.return_value = (
            "https://setup.example/recovery#token=one-use"
        )
        return client, (
            mock.patch(
                "pandrator_manager.launcher.install_stable_launcher",
                side_effect=install,
            ),
            mock.patch(
                "pandrator_manager.tray_lifecycle.stop_tray_background",
                side_effect=stop,
            ),
            mock.patch(
                "pandrator_manager.tray.launch_tray_background",
                side_effect=launch,
            ),
            mock.patch(
                "pandrator_manager.client.ManagerClient.ensure_running",
                return_value=client,
            ),
            mock.patch(
                "pandrator_manager.client.ManagerClient.stop_older",
                return_value=None,
            ),
            mock.patch(
                "pandrator_manager.launcher.remember_workspace",
                return_value=Path(self.temporary.name) / "manager-launcher.json",
            ),
            mock.patch(
                "pandrator_manager.launcher.open_desktop_url", return_value=True
            ),
            mock.patch(
                "pandrator_manager.tray.desktop_session_available",
                return_value=True,
            ),
        )

    def test_setup_stops_the_tray_before_installing_and_starts_it_again(self):
        events = []
        runtime = LauncherRuntime(
            mode="native_launcher", executable=self.source, sha256="a" * 64
        )
        _client, patches = self._setup_patches(
            stop=lambda _layout: (events.append("stop") or True, ""),
            install=lambda _layout, **_kwargs: (
                events.append("install") or runtime
            ),
            launch=lambda _layout: (events.append("launch") or True, ""),
        )
        with (
            patches[0],
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6],
            patches[7],
            mock.patch.object(sys, "frozen", False, create=True),
            mock.patch("builtins.print"),
        ):
            screen = io.StringIO()
            with mock.patch("sys.stdout", screen):
                self.assertEqual(
                    0,
                    main(
                        [
                            "setup",
                            "--workspace",
                            str(self.layout.workspace),
                            "--no-open",
                        ]
                    ),
                )
        self.assertEqual(events, ["stop", "install", "launch"])

    def test_setup_leaves_the_tray_alone_without_a_graphical_session(self):
        events = []
        runtime = LauncherRuntime(
            mode="native_launcher", executable=self.source, sha256="a" * 64
        )
        _client, patches = self._setup_patches(
            stop=lambda _layout: (events.append("stop") or True, ""),
            install=lambda _layout, **_kwargs: (
                events.append("install") or runtime
            ),
            launch=lambda _layout: (events.append("launch") or True, ""),
        )
        with (
            patches[0],
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6],
            mock.patch(
                "pandrator_manager.tray.desktop_session_available",
                return_value=False,
            ),
            mock.patch.object(sys, "frozen", False, create=True),
        ):
            self.assertEqual(
                0,
                main(
                    [
                        "setup",
                        "--workspace",
                        str(self.layout.workspace),
                        "--no-open",
                    ]
                ),
            )
        self.assertEqual(events, ["install"])

    def test_setup_starts_the_tray_again_when_installing_the_launcher_fails(self):
        events = []

        def install(_layout, **_kwargs):
            events.append("install")
            raise RuntimeError("disk full")

        _client, patches = self._setup_patches(
            stop=lambda _layout: (events.append("stop") or True, ""),
            install=install,
            launch=lambda _layout: (events.append("launch") or True, ""),
        )
        with (
            patches[0],
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6],
            patches[7],
            mock.patch.object(sys, "frozen", False, create=True),
        ):
            result = main(
                [
                    "setup",
                    "--workspace",
                    str(self.layout.workspace),
                    "--no-open",
                ]
            )
        self.assertEqual(1, result)
        self.assertEqual(events, ["stop", "install", "launch"])
        self.assertIn(
            "disk full",
            (launcher_settings_directory() / "launcher.log").read_text(encoding="utf-8"),
        )

    def test_graphical_setup_restarts_the_tray_only_once(self):
        events = []
        runtime = LauncherRuntime(
            mode="native_launcher", executable=self.source, sha256="a" * 64
        )
        _client, patches = self._setup_patches(
            stop=lambda _layout: (events.append("stop") or True, ""),
            install=lambda _layout, **_kwargs: (
                events.append("install") or runtime
            ),
            launch=lambda _layout: (events.append("launch") or True, ""),
        )
        with (
            patches[0],
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6],
            patches[7],
            mock.patch.object(sys, "frozen", True, create=True),
            mock.patch("pandrator_manager.tray.configure_tray_autostart"),
            mock.patch("builtins.print"),
        ):
            self.assertEqual(
                0,
                main(["setup", "--workspace", str(self.layout.workspace)]),
            )
        self.assertEqual(events, ["stop", "install", "launch"])

    def test_graphical_setup_does_not_print_the_one_use_recovery_token(self):
        client = mock.Mock()
        client.recovery_url.return_value = (
            "https://setup.example/recovery#token=one-use"
        )
        runtime = LauncherRuntime(
            mode="native_launcher",
            executable=self.source,
            sha256="a" * 64,
        )
        with (
            mock.patch(
                "pandrator_manager.launcher.install_stable_launcher",
                return_value=runtime,
            ),
            mock.patch(
                "pandrator_manager.client.ManagerClient.ensure_running",
                return_value=client,
            ),
            mock.patch(
                "pandrator_manager.launcher.remember_workspace",
                return_value=Path(self.temporary.name) / "manager-launcher.json",
            ),
            mock.patch(
                "pandrator_manager.launcher.open_desktop_url",
                return_value=True,
            ),
            mock.patch.object(sys, "frozen", True, create=True),
            mock.patch(
                "pandrator_manager.tray.configure_tray_autostart",
            ),
            mock.patch(
                "pandrator_manager.tray.launch_tray_background",
                return_value=(True, ""),
            ) as launch_tray,
            mock.patch("builtins.print") as output,
        ):
            result = main(
                [
                    "setup",
                    "--workspace",
                    str(self.layout.workspace),
                ]
            )

        self.assertEqual(0, result)
        payload = json.loads(output.call_args.args[0])
        self.assertTrue(payload["browser_opened"])
        self.assertTrue(payload["tray_started"])
        self.assertIsNone(payload["recovery_url"])
        launch_tray.assert_called_once_with(self.layout)


class _FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps: list[float] = []
        self.on_sleep = None

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        if self.on_sleep is not None:
            self.on_sleep(len(self.sleeps))


class _FakeStore:
    def __init__(self, active=()):
        self.active = list(active)

    def list_operations(self, *, active_only: bool = False, limit: int = 100):
        del limit
        return list(self.active) if active_only else []


class LauncherRenewalTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.root = root
        self.layout = WorkspaceLayout.from_value(root / "workspace")
        self.layout.workspace.mkdir()
        self.processes: list[subprocess.Popen] = []
        self.addCleanup(self._stop_processes)
        # The tests themselves may run inside a systemd service.
        service = mock.patch(
            "pandrator_manager.tray_lifecycle._user_service", return_value=None
        )
        service.start()
        self.addCleanup(service.stop)

    def _stop_processes(self) -> None:
        for process in self.processes:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)

    def _install_launcher_at(self, version: str, source: Path):
        with mock.patch.object(launcher_runtime, "__version__", version):
            return install_stable_launcher(self.layout, source=source)

    def _launcher_environment(self) -> dict[str, str]:
        return {
            **os.environ,
            "PYTHONHOME": sys.base_prefix,
            "LD_LIBRARY_PATH": str(Path(sys.base_prefix) / "lib"),
            "PATH": os.pathsep.join((sys.base_prefix, os.environ.get("PATH", ""))),
        }

    def _spawn_tray_from(self, executable: Path) -> subprocess.Popen:
        process = subprocess.Popen(
            [
                str(executable),
                "-S",
                "-c",
                "import time; time.sleep(120)",
                "tray",
                "--workspace",
                str(self.layout.workspace),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=self._launcher_environment(),
        )
        self.processes.append(process)
        self._write_tray_identity(process)
        return process

    def _spawn_helper_from(self, executable: Path) -> subprocess.Popen:
        process = subprocess.Popen(
            [
                str(executable),
                "-S",
                "-c",
                "import time; time.sleep(120)",
                "handoff",
                "--workspace",
                str(self.layout.workspace),
                "--operation-id",
                "operation",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=self._launcher_environment(),
        )
        self.processes.append(process)
        return process

    def _write_tray_identity(self, process: subprocess.Popen) -> None:
        self.layout.state.mkdir(parents=True, exist_ok=True)
        (self.layout.state / "tray.pid").write_text(
            json.dumps(
                {
                    "pid": process.pid,
                    "create_time": psutil.Process(process.pid).create_time(),
                }
            ),
            encoding="ascii",
        )

    def _python_copy(self) -> Path:
        copy = self.root / "python-launcher"
        shutil.copy2(Path(sys.executable).resolve(), copy)
        copy.chmod(0o755)
        return copy

    def test_tray_running_and_update_done_stops_refreshes_and_restarts_the_tray(self):
        launcher_source = self._python_copy()
        self._install_launcher_at("0.9.39", launcher_source)
        old_tray = self._spawn_tray_from(stable_launcher_path(self.layout))
        newer = self.root / "newer-launcher"
        newer.write_bytes(b"new launcher")
        launched: list[Path] = []

        def fake_launch(layout):
            launched.append(layout.workspace)
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-S",
                    "-c",
                    "import time; time.sleep(120)",
                    "tray",
                    "--workspace",
                    str(layout.workspace),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self.processes.append(process)
            self._write_tray_identity(process)
            return True, ""

        clock = _FakeClock()
        with (
            mock.patch.object(launcher_runtime.sys, "frozen", True, create=True),
            mock.patch.object(
                daemon,
                "refresh_stable_launcher",
                side_effect=lambda layout: launcher_runtime.refresh_stable_launcher(
                    layout, source=newer
                ),
            ) as refresh,
            mock.patch(
                "pandrator_manager.tray.tray_available", return_value=(True, "")
            ),
            mock.patch(
                "pandrator_manager.tray.launch_tray_background", side_effect=fake_launch
            ) as launch,
        ):
            renewed = daemon._renew_launcher_and_tray(
                self.layout,
                _FakeStore(),
                threading.Event(),
                clock=clock,
            )
        self.assertTrue(renewed)
        refresh.assert_called_once_with(self.layout)
        self.assertEqual(
            stable_launcher_path(self.layout).read_bytes(), newer.read_bytes()
        )
        self.assertIsNotNone(old_tray.wait(timeout=5))
        launch.assert_called_once_with(self.layout)
        self.assertTrue(tray_process_running(self.layout))
        self.assertIn(5.0, clock.sleeps)
        # The process that replaced it is the one in tray.pid.
        identity = json.loads((self.layout.state / "tray.pid").read_text(encoding="ascii"))
        self.assertNotEqual(identity["pid"], old_tray.pid)

    def test_an_update_helper_that_still_runs_is_waited_for_and_then_the_launcher_is_renewed(self):
        launcher_source = self._python_copy()
        self._install_launcher_at("0.9.39", launcher_source)
        helper = self._spawn_helper_from(stable_launcher_path(self.layout))
        newer = self.root / "newer-launcher"
        newer.write_bytes(b"new launcher")
        clock = _FakeClock()

        def after_sleep(_count):
            if helper.poll() is None:
                helper.terminate()
                helper.wait(timeout=5)

        clock.on_sleep = after_sleep
        with (
            mock.patch.object(launcher_runtime.sys, "frozen", True, create=True),
            mock.patch.object(
                daemon,
                "refresh_stable_launcher",
                side_effect=lambda layout: launcher_runtime.refresh_stable_launcher(
                    layout, source=newer
                ),
            ) as refresh,
            mock.patch("pandrator_manager.tray.tray_available") as available,
            mock.patch("pandrator_manager.tray.launch_tray_background") as launch,
        ):
            renewed = daemon._renew_launcher_and_tray(
                self.layout,
                _FakeStore(),
                threading.Event(),
                clock=clock,
            )
        self.assertTrue(renewed)
        self.assertGreaterEqual(clock.now, 2.0)
        refresh.assert_called_once_with(self.layout)
        available.assert_not_called()
        launch.assert_not_called()
        self.assertEqual(
            stable_launcher_path(self.layout).read_bytes(), newer.read_bytes()
        )
        self.assertIsNotNone(helper.poll())

    def test_without_a_desktop_session_the_running_tray_is_left_alone(self):
        launcher_source = self.root / "old-launcher"
        launcher_source.write_bytes(b"old launcher")
        self._install_launcher_at("0.9.39", launcher_source)
        tray = self._spawn_tray_from(Path(sys.executable))
        clock = _FakeClock()
        with (
            mock.patch.object(launcher_runtime.sys, "frozen", True, create=True),
            mock.patch.object(daemon, "refresh_stable_launcher") as refresh,
            mock.patch(
                "pandrator_manager.tray.tray_available",
                return_value=(False, "No graphical desktop session is available."),
            ),
            mock.patch(
                "pandrator_manager.tray_lifecycle.stop_tray_background"
            ) as stop,
            mock.patch("pandrator_manager.tray.launch_tray_background") as launch,
        ):
            renewed = daemon._renew_launcher_and_tray(
                self.layout,
                _FakeStore(),
                threading.Event(),
                clock=clock,
            )
        self.assertFalse(renewed)
        refresh.assert_not_called()
        stop.assert_not_called()
        launch.assert_not_called()
        self.assertTrue(tray_process_running(self.layout))
        self.assertIsNone(tray.poll())
        self.assertEqual(stable_launcher_path(self.layout).read_bytes(), b"old launcher")

    def test_a_tray_whose_service_holds_the_manager_is_left_alone(self):
        launcher_source = self.root / "old-launcher"
        launcher_source.write_bytes(b"old launcher")
        self._install_launcher_at("0.9.39", launcher_source)
        tray = self._spawn_tray_from(Path(sys.executable))
        for exit_type, ends_together in (("main", True), ("", True), ("cgroup", False)):
            answer = subprocess.CompletedProcess([], 0, stdout=f"{exit_type}\n")
            with (
                self.subTest(exit_type=exit_type),
                mock.patch.object(tray_lifecycle.sys, "platform", "linux"),
                mock.patch.object(
                    tray_lifecycle, "_user_service", return_value="tray.service"
                ),
                mock.patch.object(
                    tray_lifecycle.subprocess, "run", return_value=answer
                ),
            ):
                self.assertEqual(
                    tray_lifecycle.tray_ends_with_this_process(self.layout),
                    ends_together,
                )
        self.assertFalse(tray_lifecycle.tray_ends_with_this_process(self.layout))
        with (
            mock.patch.object(launcher_runtime.sys, "frozen", True, create=True),
            mock.patch.object(daemon, "refresh_stable_launcher") as refresh,
            mock.patch(
                "pandrator_manager.tray.tray_available", return_value=(True, "")
            ),
            mock.patch.object(
                tray_lifecycle, "tray_ends_with_this_process", return_value=True
            ),
        ):
            self.assertFalse(
                daemon._renew_launcher_and_tray(
                    self.layout, _FakeStore(), threading.Event(), clock=_FakeClock()
                )
            )
        refresh.assert_not_called()
        self.assertIsNone(tray.poll())

    def test_a_launcher_that_cannot_be_written_still_brings_the_tray_back(self):
        launcher_source = self.root / "old-launcher"
        launcher_source.write_bytes(b"old launcher")
        self._install_launcher_at("0.9.39", launcher_source)
        old_tray = self._spawn_tray_from(Path(sys.executable))
        newer = self.root / "newer-launcher"
        newer.write_bytes(b"new launcher")
        clock = _FakeClock()

        def fake_launch(layout):
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-S",
                    "-c",
                    "import time; time.sleep(120)",
                    "tray",
                    "--workspace",
                    str(layout.workspace),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self.processes.append(process)
            self._write_tray_identity(process)
            return True, ""

        with (
            mock.patch.object(launcher_runtime.sys, "frozen", True, create=True),
            mock.patch.object(
                launcher_runtime,
                "_replace_launcher",
                side_effect=PermissionError(13, "Access is denied"),
            ),
            mock.patch.object(
                daemon,
                "refresh_stable_launcher",
                side_effect=lambda layout: launcher_runtime.refresh_stable_launcher(
                    layout, source=newer
                ),
            ),
            mock.patch(
                "pandrator_manager.tray.tray_available", return_value=(True, "")
            ),
            mock.patch(
                "pandrator_manager.tray.launch_tray_background", side_effect=fake_launch
            ) as launch,
        ):
            renewed = daemon._renew_launcher_and_tray(
                self.layout,
                _FakeStore(),
                threading.Event(),
                clock=clock,
            )
        self.assertFalse(renewed)
        self.assertIsNotNone(old_tray.wait(timeout=5))
        launch.assert_called_once_with(self.layout)
        self.assertTrue(tray_process_running(self.layout))
        self.assertEqual(stable_launcher_path(self.layout).read_bytes(), b"old launcher")

    def test_a_current_launcher_does_nothing(self):
        source = self.root / "current-launcher"
        source.write_bytes(b"current launcher")
        self._install_launcher_at(__version__, source)
        clock = _FakeClock()
        with (
            mock.patch.object(launcher_runtime.sys, "frozen", True, create=True),
            mock.patch.object(daemon, "refresh_stable_launcher") as refresh,
            mock.patch("pandrator_manager.tray.tray_available") as available,
            mock.patch("pandrator_manager.tray_lifecycle.stop_tray_background") as stop,
            mock.patch("pandrator_manager.tray.launch_tray_background") as launch,
        ):
            renewed = daemon._renew_launcher_and_tray(
                self.layout,
                _FakeStore(active=[object()]),
                threading.Event(),
                clock=clock,
            )
        self.assertFalse(renewed)
        self.assertEqual(clock.sleeps, [])
        refresh.assert_not_called()
        available.assert_not_called()
        stop.assert_not_called()
        launch.assert_not_called()

    def test_the_daemons_shutdown_ends_the_release_wait_and_restarts_the_tray(
        self,
    ):
        source = self.root / "old-launcher"
        source.write_bytes(b"old launcher")
        self._install_launcher_at("0.9.39", source)
        shutdown = threading.Event()
        clock = _FakeClock()
        clock.on_sleep = lambda _count: shutdown.set()
        with (
            mock.patch.object(launcher_runtime.sys, "frozen", True, create=True),
            mock.patch(
                "pandrator_manager.tray.tray_available",
                return_value=(True, ""),
            ),
            mock.patch(
                "pandrator_manager.tray.launch_tray_background",
                return_value=(True, ""),
            ) as launch,
            mock.patch.object(
                tray_lifecycle, "tray_process_running", return_value=True
            ),
            mock.patch.object(
                tray_lifecycle, "tray_ends_with_this_process", return_value=False
            ),
            mock.patch.object(
                tray_lifecycle,
                "stop_tray_background",
                return_value=(True, ""),
            ) as stop,
            mock.patch.object(
                daemon,
                "_launcher_is_running",
                side_effect=lambda _layout, *, include_tray=True: include_tray,
            ),
            mock.patch.object(
                daemon, "refresh_stable_launcher", return_value=None
            ),
        ):
            renewed = daemon._renew_launcher_and_tray(
                self.layout,
                _FakeStore(),
                shutdown,
                clock=clock,
            )
        self.assertFalse(renewed)
        self.assertTrue(shutdown.is_set())
        stop.assert_called_once_with(self.layout)
        launch.assert_called_once_with(self.layout)
        self.assertEqual(clock.sleeps, [0.5, 5.0])

    def test_the_daemons_shutdown_ends_the_wait(self):
        source = self.root / "old-launcher"
        source.write_bytes(b"old launcher")
        self._install_launcher_at("0.9.39", source)
        shutdown = threading.Event()
        clock = _FakeClock()
        clock.on_sleep = lambda _count: shutdown.set()
        with (
            mock.patch.object(launcher_runtime.sys, "frozen", True, create=True),
            mock.patch.object(daemon, "refresh_stable_launcher") as refresh,
            mock.patch("pandrator_manager.tray.tray_available") as available,
            mock.patch("pandrator_manager.tray_lifecycle.stop_tray_background") as stop,
            mock.patch("pandrator_manager.tray.launch_tray_background") as launch,
        ):
            renewed = daemon._renew_launcher_and_tray(
                self.layout,
                _FakeStore(active=[object()]),
                shutdown,
                clock=clock,
            )
        self.assertFalse(renewed)
        self.assertTrue(clock.sleeps)
        refresh.assert_not_called()
        available.assert_not_called()
        stop.assert_not_called()
        launch.assert_not_called()


class WorkspaceSelectionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.config = self.root / "config"
        self.environ = {
            "LOCALAPPDATA": str(self.config),
            "XDG_CONFIG_HOME": str(self.config),
        }
        self.workspace = self.root / "selected"
        self.workspace.mkdir()

    def test_workspace_preference_is_atomic_and_shared_by_future_defaults(self):
        with mock.patch(
            "pandrator_manager.control_files.protect_path"
        ):
            path = remember_workspace(
                self.workspace,
                system="windows",
                environ=self.environ,
                home=self.home,
            )

        self.assertEqual(
            path,
            launcher_settings_path(
                system="windows",
                environ=self.environ,
                home=self.home,
            ),
        )
        payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(1, payload["schema_version"])
        self.assertEqual(str(self.workspace.resolve()), payload["workspace"])
        self.assertEqual(
            self.workspace.resolve(),
            load_remembered_workspace(
                system="windows",
                environ=self.environ,
                home=self.home,
            ),
        )
        self.assertEqual(
            self.workspace.resolve(),
            default_workspace(environ=self.environ, home=self.home),
        )
        self.assertEqual([], list(path.parent.glob("*.tmp")))

    def test_legacy_qt_workspace_preference_remains_discoverable(self):
        legacy = legacy_launcher_settings_path(
            system="linux",
            environ=self.environ,
            home=self.home,
        )
        legacy.parent.mkdir(parents=True)
        legacy.write_text(
            json.dumps({"workspace": str(self.workspace)}),
            encoding="utf-8",
        )

        self.assertEqual(
            self.workspace.resolve(),
            load_remembered_workspace(
                system="linux",
                environ=self.environ,
                home=self.home,
            ),
        )

    def test_invalid_current_preference_never_falls_back_to_stale_legacy_path(self):
        current = launcher_settings_path(
            system="linux",
            environ=self.environ,
            home=self.home,
        )
        legacy = legacy_launcher_settings_path(
            system="linux",
            environ=self.environ,
            home=self.home,
        )
        current.parent.mkdir(parents=True)
        current.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "workspace": str(self.root / "missing"),
                }
            ),
            encoding="utf-8",
        )
        legacy.write_text(
            json.dumps({"workspace": str(self.workspace)}),
            encoding="utf-8",
        )

        self.assertIsNone(
            load_remembered_workspace(
                system="linux",
                environ=self.environ,
                home=self.home,
            )
        )

    def test_resolution_precedence_prevents_workspace_drift(self):
        remembered = self.root / "remembered"
        remembered.mkdir()
        environment = self.root / "environment"
        environment.mkdir()
        explicit = self.root / "explicit"
        explicit.mkdir()

        with (
            mock.patch(
                "pandrator_manager.launcher.load_remembered_workspace",
                return_value=remembered,
            ),
            mock.patch(
                "pandrator_manager.launcher._installed_launcher_workspace",
                return_value=self.workspace,
            ),
        ):
            environment_result = resolve_launcher_workspace(
                None,
                command="start",
                environ={"PANDRATOR_WORKSPACE": str(environment)},
                home=self.home,
            )
            installed_result = resolve_launcher_workspace(
                None,
                command="start",
                environ={},
                home=self.home,
            )
            explicit_result = resolve_launcher_workspace(
                explicit,
                command="setup",
                environ={"PANDRATOR_WORKSPACE": str(environment)},
                home=self.home,
            )

        self.assertEqual(environment.resolve(), environment_result.workspace)
        self.assertEqual("environment", environment_result.source)
        self.assertEqual(self.workspace.resolve(), installed_result.workspace)
        self.assertEqual("installed_launcher", installed_result.source)
        self.assertEqual(explicit.resolve(), explicit_result.workspace)
        self.assertEqual("command_line", explicit_result.source)

    def test_first_setup_selects_a_folder_and_cancellation_has_no_fallback(self):
        with (
            mock.patch(
                "pandrator_manager.launcher.load_remembered_workspace",
                return_value=None,
            ),
            mock.patch(
                "pandrator_manager.launcher._installed_launcher_workspace",
                return_value=None,
            ),
            mock.patch(
                "pandrator_manager.launcher.select_workspace_directory",
                side_effect=[self.workspace, None],
            ),
        ):
            selected = resolve_launcher_workspace(
                None,
                command="setup",
                environ={},
                home=self.home,
            )
            cancelled = resolve_launcher_workspace(
                None,
                command="setup",
                environ={},
                home=self.home,
            )

        self.assertEqual(self.workspace.resolve(), selected.workspace)
        self.assertEqual("folder_chooser", selected.source)
        self.assertTrue(cancelled.cancelled)
        self.assertEqual("cancelled", cancelled.source)

    def test_forced_picker_reports_unavailable_instead_of_changing_location(self):
        with (
            mock.patch(
                "pandrator_manager.launcher.load_remembered_workspace",
                return_value=self.workspace,
            ),
            mock.patch(
                "pandrator_manager.launcher._installed_launcher_workspace",
                return_value=None,
            ),
            mock.patch(
                "pandrator_manager.launcher.select_workspace_directory",
                side_effect=WorkspaceSelectionUnavailable("no desktop"),
            ),
            self.assertRaises(ManagerError) as raised,
        ):
            resolve_launcher_workspace(
                None,
                command="setup",
                choose_workspace=True,
                environ={},
                home=self.home,
            )

        self.assertEqual(
            "workspace_selection_unavailable",
            raised.exception.code,
        )

    def test_the_folder_question_says_where_the_folder_goes_and_how_much_room(self):
        with mock.patch(
            "pandrator_manager.workspace_selection.shutil.which",
            side_effect=lambda name: "/usr/bin/zenity" if name == "zenity" else None,
        ):
            command = _desktop_command(self.home, system="linux")
        assert command is not None
        title = next(
            part for part in command if part.startswith("--title=")
        )
        self.assertIn("Pandrator folder is created inside", title)
        self.assertIn("4 to 5 GB", title)
        self.assertIn("Pandrator folder will be created inside", WINDOWS_FOLDER_PROMPT)
        self.assertIn("4 to 5 GB", WINDOWS_FOLDER_PROMPT)

    def test_a_chosen_empty_pandrator_folder_is_taken_as_the_installation(self):
        inner = self.root / "Pandrator"
        inner.mkdir()
        with mock.patch(
            "pandrator_manager.workspace_selection._select_command_directory",
            return_value=inner,
        ):
            selected = select_workspace_directory(
                self.root,
                system="linux",
                environ={"DISPLAY": ":0"},
            )
        self.assertEqual(self.root.resolve(), selected)

    def test_a_chosen_folder_holding_an_installation_is_taken_as_the_installation(self):
        inner = self.root / "Pandrator"
        (inner / "state").mkdir(parents=True)
        (inner / "state" / "manager.sqlite3").write_bytes(b"")
        with mock.patch(
            "pandrator_manager.workspace_selection._select_command_directory",
            return_value=inner,
        ):
            selected = select_workspace_directory(
                self.root,
                system="linux",
                environ={"DISPLAY": ":0"},
            )
        self.assertEqual(self.root.resolve(), selected)

    def test_another_folder_called_pandrator_is_not_reinterpreted(self):
        inner = self.root / "Pandrator"
        inner.mkdir()
        (inner / "notes.txt").write_text("keep", encoding="utf-8")
        with mock.patch(
            "pandrator_manager.workspace_selection._select_command_directory",
            return_value=inner,
        ):
            selected = select_workspace_directory(
                self.root,
                system="linux",
                environ={"DISPLAY": ":0"},
            )
        self.assertEqual(inner.resolve(), selected)

    def test_resolution_accepts_an_empty_inner_pandrator_folder(self):
        parent = self.root / "chosen"
        inner = parent / "Pandrator"
        inner.mkdir(parents=True)
        resolution = resolve_launcher_workspace(
            inner,
            command="setup",
            environ={},
            home=self.home,
        )
        self.assertEqual(parent.resolve(), resolution.workspace)

    def test_headless_linux_never_invokes_a_desktop_chooser(self):
        with self.assertRaises(WorkspaceSelectionUnavailable) as raised:
            select_workspace_directory(
                self.home,
                system="linux",
                environ={},
            )

        self.assertIn("graphical", str(raised.exception))

    @unittest.skipUnless(
        os.name == "nt",
        "Windows shell chooser construction requires Win32.",
    )
    def test_windows_native_chooser_cancellation_is_side_effect_free(self):
        import ctypes

        shell32 = ctypes.windll.shell32
        ole32 = ctypes.windll.ole32
        with (
            mock.patch.object(
                shell32,
                "SHBrowseForFolderW",
                return_value=None,
            ),
            mock.patch.object(
                ole32,
                "CoInitializeEx",
                return_value=0,
            ),
            mock.patch.object(ole32, "CoUninitialize"),
        ):
            selected = _select_windows_directory(self.home)

        self.assertIsNone(selected)


class LauncherStartTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.home = self.root / "home"
        self.config = self.root / "config"
        self.data = self.root / "data"
        self.runtime = self.root / "runtime"
        for path in (
            self.home,
            self.config,
            self.data,
            self.runtime,
            self.root / "appdata",
            self.root / "localappdata",
        ):
            path.mkdir()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.environ = {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.config),
            "XDG_DATA_HOME": str(self.data),
            "XDG_RUNTIME_DIR": str(self.runtime),
            "APPDATA": str(self.root / "appdata"),
            "LOCALAPPDATA": str(self.root / "localappdata"),
            "PANDRATOR_WORKSPACE": str(self.workspace),
        }
        patch = mock.patch.dict(os.environ, self.environ)
        patch.start()
        self.addCleanup(patch.stop)
        for key in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_RUNTIME_DIR"):
            self.assertTrue(
                Path(os.environ[key]).resolve().is_relative_to(self.root),
                f"{key} is not temporary",
            )
        self.layout = WorkspaceLayout.from_value(self.workspace)

    def _response_text(self, *arguments: str) -> tuple[int, str, str]:
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = main(list(arguments))
        return code, output.getvalue(), errors.getvalue()

    def _open_client(self) -> mock.Mock:
        client = mock.Mock()
        client.status.return_value = {"active_operation_id": None}
        client.application.return_value = {"installed": True}
        client.launch.return_value = "http://127.0.0.1:8097/app"
        client.recovery_url.return_value = "http://127.0.0.1:8098/recovery"
        return client

    def test_start_twice_installs_then_opens_pandrator(self):
        source = self.root / "launcher-source"
        source.write_bytes(b"current launcher")

        def install(layout, **_kwargs):
            return install_stable_launcher(layout, source=source)

        installer = mock.Mock(side_effect=install)
        client = self._open_client()
        with (
            mock.patch(
                "pandrator_manager.launcher.install_stable_launcher", installer
            ),
            mock.patch.object(
                launcher_runtime, "__version__", __version__
            ),
            mock.patch(
                "pandrator_manager.launcher.__version__", __version__
            ),
            mock.patch(
                "pandrator_manager.tray.desktop_session_available",
                return_value=False,
            ),
            mock.patch.object(ManagerClient, "stop_older", return_value=None),
            mock.patch.object(
                ManagerClient, "ensure_running", return_value=client
            ) as ensure,
            mock.patch(
                "pandrator_manager.launcher.open_desktop_url", return_value=True
            ) as opened,
        ):
            first_code, _, first_errors = self._response_text()
            self.layout.database.parent.mkdir(parents=True, exist_ok=True)
            self.layout.database.touch()
            second_code, _, second_errors = self._response_text()

        self.assertEqual(0, first_code, first_errors)
        self.assertEqual(0, second_code, second_errors)
        self.assertEqual(2, ensure.call_count)
        installer.assert_called_once()
        client.launch.assert_called_once_with()
        self.assertEqual(
            "http://127.0.0.1:8097/app",
            opened.call_args_list[-1].args[0],
        )

    def test_open_shows_the_tray_icon_when_the_computer_did_not(self):
        self.layout.database.parent.mkdir(parents=True, exist_ok=True)
        self.layout.database.touch()
        client = self._open_client()
        for running, starts in ((False, 1), (True, 0)):
            with (
                self.subTest(running=running),
                mock.patch.object(ManagerClient, "ensure_running", return_value=client),
                mock.patch.object(sys, "frozen", True, create=True),
                mock.patch(
                    "pandrator_manager.tray_lifecycle.tray_process_running",
                    return_value=running,
                ),
                mock.patch(
                    "pandrator_manager.tray.launch_tray_background",
                    return_value=(True, ""),
                ) as tray,
                mock.patch(
                    "pandrator_manager.launcher.open_desktop_url", return_value=True
                ),
            ):
                code, _, errors = self._response_text(
                    "open", "--workspace", str(self.workspace)
                )
                self.assertEqual(0, code, errors)
                self.assertEqual(starts, tray.call_count)

    def test_a_failed_open_leaves_an_empty_folder_empty(self):
        chosen = self.root / "Pandrator"
        chosen.mkdir()
        code, _, errors = self._response_text("open", "--workspace", str(chosen))
        self.assertEqual(1, code)
        self.assertIn(str(launcher_settings_directory() / "launcher.log"), errors)
        self.assertEqual([], list(chosen.iterdir()))

    def test_setup_goes_on_beside_what_an_uninstall_could_not_delete(self):
        operation_id = "held-back"
        control = uninstall_module._safe_control_root(self.layout, create=True)
        quarantine = control / f"{operation_id}.quarantine"
        quarantine.mkdir()
        (quarantine / "recording.wav").write_bytes(b"speech")
        uninstall_module._write_status(
            uninstall_module.uninstall_status_path(self.layout, operation_id),
            {
                "status": "succeeded_with_cleanup_residue",
                "operation_id": operation_id,
                "cleanup_residue": str(quarantine),
            },
        )
        connected = mock.Mock()
        connected.recovery_page_ready.return_value = True
        with (
            mock.patch.object(
                uninstall_module, "_remove_quarantine", side_effect=OSError("in use")
            ),
            mock.patch.object(ManagerClient, "discover", return_value=connected),
        ):
            launcher_module._clear_completed_uninstalls(self.layout)
            self.assertIs(
                connected,
                ManagerClient.ensure_running(self.workspace, reinstall=True),
            )
            with self.assertRaises(ProductUninstalled):
                ManagerClient.ensure_running(self.workspace)
        self.assertTrue(quarantine.is_dir())
        launcher_module._clear_completed_uninstalls(self.layout)
        self.assertFalse(quarantine.exists())
        self.assertFalse(uninstall_module.uninstall_statuses(self.layout))

    def test_open_goes_to_the_manager_when_pandrator_is_not_installed(self):
        self.layout.database.parent.mkdir(parents=True, exist_ok=True)
        self.layout.database.touch()
        client = self._open_client()
        client.application.return_value = {"installed": False}
        with (
            mock.patch.object(ManagerClient, "ensure_running", return_value=client),
            mock.patch(
                "pandrator_manager.launcher.open_desktop_url", return_value=True
            ) as opened,
        ):
            code, _, errors = self._response_text(
                "open", "--workspace", str(self.workspace)
            )
        self.assertEqual(0, code, errors)
        client.launch.assert_not_called()
        self.assertEqual(
            "http://127.0.0.1:8098/recovery",
            opened.call_args_list[0].args[0],
        )

    def test_open_goes_to_the_manager_while_an_operation_runs(self):
        self.layout.database.parent.mkdir(parents=True, exist_ok=True)
        self.layout.database.touch()
        client = self._open_client()
        client.status.return_value = {"active_operation_id": "operation-one"}
        with (
            mock.patch.object(ManagerClient, "ensure_running", return_value=client),
            mock.patch(
                "pandrator_manager.launcher.open_desktop_url", return_value=True
            ) as opened,
        ):
            code, _, errors = self._response_text(
                "open", "--workspace", str(self.workspace)
            )
        self.assertEqual(0, code, errors)
        client.launch.assert_not_called()
        self.assertEqual(
            "http://127.0.0.1:8098/recovery",
            opened.call_args_list[0].args[0],
        )

    def test_open_goes_to_the_manager_when_pandrator_does_not_start(self):
        self.layout.database.parent.mkdir(parents=True, exist_ok=True)
        self.layout.database.touch()
        client = self._open_client()
        client.launch.side_effect = ManagerError(
            "application_launch_failed", "Pandrator did not start."
        )
        with (
            mock.patch.object(ManagerClient, "ensure_running", return_value=client),
            mock.patch(
                "pandrator_manager.launcher.open_desktop_url", return_value=True
            ) as opened,
        ):
            code, output, errors = self._response_text(
                "open", "--workspace", str(self.workspace)
            )
        self.assertEqual(0, code, errors)
        self.assertEqual(
            "http://127.0.0.1:8098/recovery",
            opened.call_args_list[0].args[0],
        )
        self.assertIn("Pandrator did not start", output)

    def test_an_older_download_hands_over_to_the_installed_launcher(self):
        source = self.root / "launcher-0.9.40"
        source.write_bytes(b"newer launcher")
        with (
            mock.patch.object(launcher_runtime, "__version__", "0.9.40"),
            mock.patch("pandrator_manager.launcher.__version__", "0.9.40"),
        ):
            installed = install_stable_launcher(self.layout, source=source)
        installed_before = stable_launcher_path(self.layout).read_bytes()
        with (
            mock.patch("pandrator_manager.launcher.__version__", "0.9.36"),
            mock.patch.object(launcher_runtime, "__version__", "0.9.36"),
            mock.patch.object(
                ManagerClient,
                "ensure_running",
                side_effect=AssertionError("the older copy started a Manager"),
            ),
            mock.patch.object(
                ManagerClient,
                "stop_older",
                side_effect=AssertionError("the older copy stopped a Manager"),
            ),
            mock.patch(
                "pandrator_manager.launcher.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0),
            ) as handover,
        ):
            code, output, errors = self._response_text(
                "setup", "--workspace", str(self.workspace), "--no-open"
            )
        self.assertEqual(0, code, errors)
        self.assertEqual(
            stable_launcher_path(self.layout).read_bytes(), installed_before
        )
        self.assertEqual(
            [
                str(installed.executable),
                "open",
                "--workspace",
                str(self.layout.workspace),
            ],
            handover.call_args.args[0],
        )
        self.assertIn("older copy", errors)
        self.assertIn("older copy", output)
        self.assertFalse(self.layout.network_configuration.exists())

    def test_a_same_version_setup_keeps_unnamed_settings_and_applies_options(self):
        from pandrator_manager.network import (
            EndpointExposure,
            NetworkConfiguration,
            load_network_configuration,
            save_network_configuration,
        )

        source = self.root / "launcher-same"
        source.write_bytes(b"current launcher")
        with (
            mock.patch.object(launcher_runtime, "__version__", __version__),
            mock.patch("pandrator_manager.launcher.__version__", __version__),
        ):
            install_stable_launcher(self.layout, source=source)
        save_network_configuration(
            self.layout,
            NetworkConfiguration(
                manager=EndpointExposure(port=9101),
                application=EndpointExposure(port=9102),
            ),
        )
        runtime = LauncherRuntime(
            mode="native_launcher",
            executable=stable_launcher_path(self.layout),
            sha256="a" * 64,
        )
        client = mock.Mock()
        client.recovery_url.return_value = "http://127.0.0.1:8098/recovery"
        with (
            mock.patch("pandrator_manager.launcher.__version__", __version__),
            mock.patch.object(launcher_runtime, "__version__", __version__),
            mock.patch(
                "pandrator_manager.launcher.install_stable_launcher",
                return_value=runtime,
            ),
            mock.patch(
                "pandrator_manager.tray.desktop_session_available",
                return_value=False,
            ),
            mock.patch.object(
                ManagerClient, "ensure_running", return_value=client
            ),
            mock.patch.object(ManagerClient, "stop_older", return_value=None),
            mock.patch(
                "pandrator_manager.launcher.open_desktop_url", return_value=False
            ),
            mock.patch("builtins.print"),
            mock.patch(
                "pandrator_manager.autostart.autostart_adapter"
            ) as autostart_adapter,
        ):
            code, _, errors = self._response_text(
                "setup", "--workspace", str(self.workspace), "--no-open"
            )
        self.assertEqual(0, code, errors)
        preserved = load_network_configuration(self.layout)
        self.assertEqual(9101, preserved.manager.port)
        self.assertEqual(9102, preserved.application.port)
        autostart_adapter.assert_not_called()

        with (
            mock.patch("pandrator_manager.launcher.__version__", __version__),
            mock.patch.object(launcher_runtime, "__version__", __version__),
            mock.patch(
                "pandrator_manager.launcher.install_stable_launcher",
                return_value=runtime,
            ),
            mock.patch(
                "pandrator_manager.tray.desktop_session_available",
                return_value=False,
            ),
            mock.patch.object(
                ManagerClient, "ensure_running", return_value=client
            ),
            mock.patch.object(ManagerClient, "stop_older", return_value=None),
            mock.patch(
                "pandrator_manager.launcher.open_desktop_url", return_value=False
            ),
            mock.patch("builtins.print"),
            mock.patch(
                "pandrator_manager.autostart.autostart_adapter"
            ) as autostart_adapter,
        ):
            code, _, errors = self._response_text(
                "setup",
                "--workspace",
                str(self.workspace),
                "--no-open",
                "--manager-port",
                "9103",
                "--autostart",
            )
        self.assertEqual(0, code, errors)
        changed = load_network_configuration(self.layout)
        self.assertEqual(9103, changed.manager.port)
        self.assertEqual(9102, changed.application.port)
        autostart_adapter.assert_called_once_with(self.layout)

    def test_a_same_version_setup_repairs_a_missing_or_damaged_launcher(self):
        source = self.root / "launcher-repair"
        source.write_bytes(b"repaired launcher")
        client = mock.Mock()
        client.recovery_url.return_value = "http://127.0.0.1:8098/recovery"
        for damage in ("missing", "corrupt-file", "corrupt-metadata"):
            with self.subTest(damage):
                workspace = self.root / f"repair-{damage}"
                workspace.mkdir()
                layout = WorkspaceLayout.from_value(workspace)
                with (
                    mock.patch.object(
                        launcher_runtime, "__version__", __version__
                    ),
                    mock.patch(
                        "pandrator_manager.launcher.__version__", __version__
                    ),
                ):
                    install_stable_launcher(layout, source=source)
                if damage == "missing":
                    stable_launcher_path(layout).unlink()
                elif damage == "corrupt-file":
                    stable_launcher_path(layout).write_bytes(b"tampered")
                else:
                    launcher_metadata_path(layout).write_text(
                        "{broken", encoding="utf-8"
                    )
                try:
                    invalid = installed_launcher(layout)
                except ManagerError:
                    invalid = None
                self.assertIsNone(invalid)
                with (
                    mock.patch("pandrator_manager.launcher.__version__", __version__),
                    mock.patch.object(
                        launcher_runtime, "__version__", __version__
                    ),
                    mock.patch.object(sys, "frozen", True, create=True),
                    mock.patch.object(sys, "executable", str(source)),
                    mock.patch(
                        "pandrator_manager.tray.desktop_session_available",
                        return_value=False,
                    ),
                    mock.patch.object(
                        ManagerClient, "ensure_running", return_value=client
                    ),
                    mock.patch.object(
                        ManagerClient, "stop_older", return_value=None
                    ),
                    mock.patch(
                        "pandrator_manager.launcher.open_desktop_url",
                        return_value=False,
                    ),
                    mock.patch("builtins.print"),
                ):
                    code, _, errors = self._response_text(
                        "setup",
                        "--workspace",
                        str(workspace),
                        "--no-open",
                    )
                self.assertEqual(0, code, errors)
                repaired = installed_launcher(layout)
                self.assertIsNotNone(repaired)
                self.assertEqual(
                    source.read_bytes(),
                    stable_launcher_path(layout).read_bytes(),
                )

    def test_a_newer_download_takes_over_an_older_running_manager(self):
        old_source = self.root / "launcher-0.9.42"
        old_source.write_bytes(b"older launcher")
        new_source = self.root / "launcher-0.9.43"
        new_source.write_bytes(b"newer launcher")
        with (
            mock.patch.object(launcher_runtime, "__version__", "0.9.42"),
            mock.patch("pandrator_manager.launcher.__version__", "0.9.42"),
        ):
            install_stable_launcher(self.layout, source=old_source)
        self.layout.database.parent.mkdir(parents=True, exist_ok=True)
        self.layout.database.touch()
        running = mock.Mock()
        running.descriptor = mock.Mock(manager_version="0.9.42")
        running.request.return_value.json.return_value = {"items": []}
        running._wait_for_shutdown_confirmation.return_value = True
        client = self._open_client()
        with (
            mock.patch("pandrator_manager.launcher.__version__", "0.9.43"),
            mock.patch.object(launcher_runtime, "__version__", "0.9.43"),
            mock.patch.object(ManagerClient, "discover", return_value=running),
            mock.patch.object(
                ManagerClient, "ensure_running", return_value=client
            ) as ensure,
            mock.patch.object(sys, "frozen", True, create=True),
            mock.patch.object(sys, "executable", str(new_source)),
            mock.patch(
                "pandrator_manager.tray.desktop_session_available",
                return_value=False,
            ),
            mock.patch(
                "pandrator_manager.tray.launch_tray_background",
                return_value=(True, ""),
            ),
            mock.patch(
                "pandrator_manager.launcher.open_desktop_url", return_value=False
            ),
            mock.patch("builtins.print"),
        ):
            code, _, errors = self._response_text()
        self.assertEqual(0, code, errors)
        ensure.assert_called_once()
        running.stop_manager.assert_called_once_with(only_when_idle=True)
        self.assertEqual(
            new_source.read_bytes(),
            stable_launcher_path(self.layout).read_bytes(),
        )
        metadata = json.loads(
            launcher_metadata_path(self.layout).read_text(encoding="utf-8")
        )
        self.assertEqual("0.9.43", metadata["manager_version"])

    def test_an_old_download_steps_aside_for_open_and_default(self):
        newer_source = self.root / "launcher-newer"
        newer_source.write_bytes(b"newer launcher")
        with (
            mock.patch.object(launcher_runtime, "__version__", "0.9.44"),
            mock.patch("pandrator_manager.launcher.__version__", "0.9.44"),
        ):
            installed = install_stable_launcher(self.layout, source=newer_source)
        self.layout.database.parent.mkdir(parents=True, exist_ok=True)
        self.layout.database.touch()
        for arguments in ([], ["open", "--workspace", str(self.workspace)]):
            with self.subTest(arguments):
                with (
                    mock.patch(
                        "pandrator_manager.launcher.__version__", "0.9.43"
                    ),
                    mock.patch.object(
                        launcher_runtime, "__version__", "0.9.43"
                    ),
                    mock.patch.object(
                        ManagerClient,
                        "ensure_running",
                        side_effect=AssertionError("the old copy started a Manager"),
                    ),
                    mock.patch(
                        "pandrator_manager.launcher.subprocess.run",
                        return_value=subprocess.CompletedProcess([], 0),
                    ) as handover,
                ):
                    code, output, errors = self._response_text(*arguments)
                self.assertEqual(0, code, errors)
                self.assertEqual(
                    [
                        str(installed.executable),
                        "open",
                        "--workspace",
                        str(self.layout.workspace),
                    ],
                    handover.call_args.args[0],
                )
                self.assertIn("older copy", errors)
                self.assertIn("older copy", output)

    def test_setup_clears_a_finished_uninstall_first(self):
        from pandrator_manager import uninstall as uninstall_module

        uninstall_module._safe_control_root(self.layout, create=True)
        operation_id = "operation-one"
        uninstall_module._write_status(
            uninstall_module.uninstall_status_path(self.layout, operation_id),
            {"status": "succeeded", "operation_id": operation_id},
        )
        client = mock.Mock()
        client.recovery_url.return_value = "http://127.0.0.1:8098/recovery"

        def ensure_running(workspace, **_kwargs):
            if uninstall_module.uninstall_statuses(self.layout):
                raise AssertionError("the finished uninstall record is still there")
            return client

        runtime = LauncherRuntime(
            mode="native_launcher",
            executable=self.root / "launcher",
            sha256="a" * 64,
        )
        with (
            mock.patch(
                "pandrator_manager.launcher.install_stable_launcher",
                return_value=runtime,
            ),
            mock.patch(
                "pandrator_manager.tray.desktop_session_available",
                return_value=False,
            ),
            mock.patch.object(
                ManagerClient, "ensure_running", side_effect=ensure_running
            ),
            mock.patch.object(ManagerClient, "stop_older", return_value=None),
            mock.patch(
                "pandrator_manager.launcher.open_desktop_url", return_value=False
            ),
        ):
            code, _, errors = self._response_text(
                "setup", "--workspace", str(self.workspace), "--no-open"
            )
        self.assertEqual(0, code, errors)
        self.assertFalse(uninstall_module.uninstall_statuses(self.layout))

    def test_ordinary_problems_become_a_short_message_with_the_log_path(self):
        result_file = self.root / "setup-result.json"
        code, _, errors = self._response_text(
            "setup",
            "--workspace",
            str(self.workspace),
            "--remote-setup-url",
            "http://pandrator.example:8098",
            "--no-open",
            "--result-file",
            str(result_file),
        )
        self.assertEqual(1, code)
        log_path = launcher_settings_directory() / "launcher.log"
        self.assertTrue(log_path.is_file())
        self.assertIn(str(log_path), errors)
        self.assertIn("--allow-insecure-private-network", errors)
        payload = json.loads(result_file.read_text(encoding="utf-8"))
        self.assertEqual("failed", payload["status"])
        self.assertIn(str(log_path), payload["message"])
        self.assertIn("could not start", payload["message"])
        self.assertIn("Traceback", log_path.read_text(encoding="utf-8"))


class _FakeWinRegKey:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None


class _FakeWinReg:
    HKEY_CURRENT_USER = 1
    KEY_SET_VALUE = 2
    REG_SZ = 1
    REG_DWORD = 4

    def __init__(self) -> None:
        self.values: dict[str, object] = {}
        self.types: dict[str, int] = {}
        self.deleted_keys: list[str] = []

    def CreateKeyEx(self, _hive, _sub_key, _reserved, _access):
        return _FakeWinRegKey()

    def OpenKey(self, _hive, _sub_key):
        return _FakeWinRegKey()

    def QueryValueEx(self, _key, name):
        if name not in self.values:
            raise FileNotFoundError(name)
        return self.values[name], self.types.get(name, 1)

    def SetValueEx(self, _key, name, _reserved, value_type, value):
        self.values[name] = value
        self.types[name] = value_type

    def DeleteValue(self, _key, name):
        if name not in self.values:
            raise FileNotFoundError(name)
        del self.values[name]
        self.types.pop(name, None)

    def DeleteKey(self, _hive, sub_key):
        self.deleted_keys.append(sub_key)
        self.values.clear()
        self.types.clear()


class DesktopEntryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.data = self.root / "data"
        self.config = self.root / "config"
        self.data.mkdir()
        self.config.mkdir()
        self.environ = {
            "HOME": str(self.root / "home"),
            "XDG_DATA_HOME": str(self.data),
            "XDG_CONFIG_HOME": str(self.config),
            "PANDRATOR_WORKSPACE": str(self.root / "workspace"),
        }
        (self.root / "home").mkdir()
        patch = mock.patch.dict(os.environ, self.environ)
        patch.start()
        self.addCleanup(patch.stop)

    @unittest.skipIf(os.name == "nt", "the menu entry of Linux")
    def test_linux_entry_and_icon_follow_the_workspace_path(self):
        from pandrator_manager.desktop_entry import (
            install_desktop_entry,
            linux_desktop_entry_path,
            linux_icon_path,
            remove_desktop_entry,
        )

        workspace = self.root / "Moje książki Łukasz" / "My Work"
        workspace.mkdir(parents=True)
        layout = WorkspaceLayout.from_value(workspace)
        executable = layout.bin / "pandrator-manager-launcher"
        entry = install_desktop_entry(layout, executable, system="linux")
        expected_entry = linux_desktop_entry_path(environ=self.environ)
        expected_icon = linux_icon_path(environ=self.environ)
        self.assertEqual(expected_entry, entry)
        self.assertTrue(expected_entry.is_file())
        self.assertTrue(expected_icon.is_file())
        text = expected_entry.read_text(encoding="utf-8")
        self.assertIn("Name=Pandrator", text)
        self.assertIn(str(executable), text)
        self.assertIn(f"Icon={expected_icon}", text)
        remove_desktop_entry(layout, system="linux", environ=self.environ)
        self.assertFalse(expected_entry.exists())
        self.assertFalse(expected_icon.exists())

    @unittest.skipIf(os.name == "nt", "the menu entry of Linux")
    def test_exec_quoting_keeps_space_quote_and_percent(self):
        from pandrator_manager.desktop_entry import (
            desktop_exec_line,
            linux_desktop_entry_content,
        )

        line = desktop_exec_line(
            ("/opt/My Books Łukasz/launcher", 'say "hi"', "100%")
        )
        self.assertIn('"/opt/My Books Łukasz/launcher"', line)
        self.assertIn('"say \\\\"hi\\\\""', line)
        self.assertIn("100%%", line)
        content = linux_desktop_entry_content(
            Path('/home/Łukasz/My "Books" 100%/launcher'),
            Path("/home/Łukasz/icon.png"),
        )
        self.assertIn(
            'Exec="/home/Łukasz/My \\\\"Books\\\\" 100%%/launcher"',
            content,
        )

    def test_the_desktop_entry_loads_in_glib(self):
        if not Path("/usr/bin/python3").is_file():
            self.skipTest("no system Python")
        from pandrator_manager.desktop_entry import desktop_exec_line

        entry = self.root / "pandrator.desktop"
        entry.write_text(
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=Pandrator\n"
            "Exec="
            + desktop_exec_line(
                ("/usr/bin/echo", "--workspace", '/home/x/My "Books" 100%')
            )
            + "\n",
            encoding="utf-8",
        )
        script = (
            "import gi\n"
            "gi.require_version('Gio', '2.0')\n"
            "from gi.repository import Gio\n"
            "import sys\n"
            "try:\n"
            "    info = Gio.DesktopAppInfo.new_from_filename(sys.argv[1])\n"
            "except TypeError as error:\n"
            "    print(error, file=sys.stderr)\n"
            "    raise SystemExit(2)\n"
            "print(info.get_commandline() if info else '')\n"
        )
        completed = subprocess.run(
            ["/usr/bin/python3", "-c", script, str(entry)],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode == 1 and "No module named 'gi'" in completed.stderr:
            self.skipTest("system Python has no GLib bindings")
        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assertIn("/usr/bin/echo", completed.stdout)
        self.assertIn("Books", completed.stdout)
        self.assertIn("100%%", completed.stdout)

    def test_windows_uninstall_values_and_shortcut_place(self):
        from pandrator_manager.desktop_entry import (
            windows_start_menu_shortcut_path,
            windows_uninstall_values,
        )

        workspace = self.root / "Users" / "Łukasz" / "My Work"
        workspace.mkdir(parents=True)
        layout = WorkspaceLayout.from_value(workspace)
        executable = layout.bin / "pandrator-manager-launcher.exe"
        values = windows_uninstall_values(layout, executable)
        self.assertEqual("Pandrator", values["DisplayName"])
        self.assertEqual(__version__, values["DisplayVersion"])
        self.assertEqual(str(layout.root), values["InstallLocation"])
        self.assertIn("--open-recovery", values["UninstallString"])
        self.assertIn(str(layout.root), values["UninstallString"])
        self.assertIn('"', values["UninstallString"])
        self.assertEqual(1, values["NoModify"])
        self.assertEqual(1, values["NoRepair"])
        shortcut = windows_start_menu_shortcut_path(
            environ={"APPDATA": str(self.root / "appdata")}
        )
        self.assertEqual("Pandrator.lnk", shortcut.name)
        self.assertIn("Start Menu", str(shortcut))

    @unittest.skipUnless(sys.platform == "win32", "needs Windows")
    def test_a_shortcut_keeps_accents_and_opens_its_program(self):
        from pandrator_manager.windows_shortcut import write_windows_shortcut

        folder = self.root / "Łukasz O'Brien"
        folder.mkdir()
        target = folder / "książka ó.cmd"
        target.write_text(
            '@echo off\r\n>"%~dp0opened.txt" echo %1\r\n', encoding="ascii"
        )
        shortcut = folder / "Żółw.lnk"
        write_windows_shortcut(shortcut, target, arguments="first")
        write_windows_shortcut(shortcut, target, arguments="second")
        getattr(os, "startfile")(shortcut)  # noqa: B009
        opened = folder / "opened.txt"
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if opened.exists() and opened.read_text(encoding="ascii").strip():
                break
            time.sleep(0.1)
        self.assertEqual("second", opened.read_text(encoding="ascii").strip())
        # The shell lets go of the shortcut a moment after it has opened it.
        while folder.exists() and time.monotonic() < deadline + 30:
            shutil.rmtree(folder, ignore_errors=True)
            time.sleep(0.1)

    def test_a_windows_without_a_shortcut_still_lists_pandrator(self):
        from pandrator_manager.desktop_entry import install_desktop_entry

        layout = WorkspaceLayout.from_value(self.root / "no-shortcut")
        registry = _FakeWinReg()
        with (
            mock.patch.dict(sys.modules, {"winreg": registry}),
            mock.patch(
                "pandrator_manager.desktop_entry.write_windows_shortcut",
                side_effect=OSError("Access is denied."),
            ),
            self.assertRaisesRegex(OSError, "Access is denied."),
        ):
            install_desktop_entry(
                layout,
                layout.bin / "pandrator-manager-launcher.exe",
                system="windows",
                environ={"APPDATA": str(self.root / "appdata")},
            )
        self.assertEqual("Pandrator", registry.values["DisplayName"])

    def test_windows_entry_is_written_and_removed_in_the_user_hive(self):
        from pandrator_manager.desktop_entry import (
            WINDOWS_UNINSTALL_KEY,
            install_desktop_entry,
            remove_desktop_entry,
            windows_start_menu_shortcut_path,
        )

        layout = WorkspaceLayout.from_value(self.root / "workspace")
        executable = layout.bin / "pandrator-manager-launcher.exe"
        appdata = self.root / "appdata"
        environ = {"APPDATA": str(appdata)}
        registry = _FakeWinReg()
        with (
            mock.patch.dict(sys.modules, {"winreg": registry}),
            mock.patch(
                "pandrator_manager.desktop_entry.write_windows_shortcut"
            ) as write,
        ):
            install_desktop_entry(
                layout,
                executable,
                system="windows",
                environ=environ,
            )
        self.assertEqual("Pandrator", registry.values["DisplayName"])
        self.assertEqual(4, registry.types["NoModify"])
        self.assertEqual(4, registry.types["NoRepair"])
        write.assert_called_once_with(
            windows_start_menu_shortcut_path(environ=environ), executable
        )
        with mock.patch.dict(sys.modules, {"winreg": registry}):
            remove_desktop_entry(layout, system="windows", environ=environ)
        self.assertEqual([], list(registry.values))
        self.assertEqual([WINDOWS_UNINSTALL_KEY], registry.deleted_keys)

    @unittest.skipIf(os.name == "nt", "the menu entry of Linux")
    def test_one_installation_does_not_remove_another_installations_entry(self):
        from pandrator_manager.desktop_entry import (
            install_desktop_entry,
            linux_desktop_entry_path,
            linux_icon_path,
            remove_desktop_entry,
        )

        first = WorkspaceLayout.from_value(self.root / "first")
        second = WorkspaceLayout.from_value(self.root / "second")
        executable = first.bin / "pandrator-manager-launcher"
        install_desktop_entry(first, executable, system="linux")
        entry = linux_desktop_entry_path(environ=self.environ)
        icon = linux_icon_path(environ=self.environ)
        self.assertTrue(entry.is_file())
        remove_desktop_entry(second, system="linux", environ=self.environ)
        self.assertTrue(entry.is_file())
        self.assertTrue(icon.is_file())
        remove_desktop_entry(first, system="linux", environ=self.environ)
        self.assertFalse(entry.exists())
        self.assertFalse(icon.exists())

    def test_a_windows_entry_of_another_installation_is_left_alone(self):
        from pandrator_manager.desktop_entry import (
            install_desktop_entry,
            remove_desktop_entry,
            windows_start_menu_shortcut_path,
        )

        first = WorkspaceLayout.from_value(self.root / "first-win")
        second = WorkspaceLayout.from_value(self.root / "second-win")
        executable = first.bin / "pandrator-manager-launcher.exe"
        appdata = self.root / "appdata"
        environ = {"APPDATA": str(appdata)}
        registry = _FakeWinReg()
        shortcut = windows_start_menu_shortcut_path(environ=environ)
        shortcut.parent.mkdir(parents=True, exist_ok=True)
        with (
            mock.patch.dict(sys.modules, {"winreg": registry}),
            mock.patch(
                "pandrator_manager.desktop_entry.write_windows_shortcut"
            ),
        ):
            install_desktop_entry(
                first,
                executable,
                system="windows",
                environ=environ,
            )
            shortcut.write_bytes(b"shortcut")
            remove_desktop_entry(second, system="windows", environ=environ)
            self.assertTrue(shortcut.is_file())
            self.assertEqual(
                str(first.root), registry.values["InstallLocation"]
            )
            remove_desktop_entry(first, system="windows", environ=environ)
        self.assertFalse(shortcut.exists())
        self.assertEqual({}, registry.values)

    def test_a_shortcut_that_could_not_be_replaced_stays_with_its_owner(self):
        from pandrator_manager.desktop_entry import (
            install_desktop_entry,
            remove_desktop_entry,
            windows_start_menu_shortcut_path,
        )

        first = WorkspaceLayout.from_value(self.root / "first-win")
        second = WorkspaceLayout.from_value(self.root / "second-win")
        environ = {"APPDATA": str(self.root / "appdata")}
        registry = _FakeWinReg()
        launcher = first.bin / "pandrator-manager-launcher.exe"
        shortcut = windows_start_menu_shortcut_path(environ=environ)
        with (
            mock.patch.dict(sys.modules, {"winreg": registry}),
            mock.patch(
                "pandrator_manager.desktop_entry.write_windows_shortcut",
                side_effect=[None, OSError("Access is denied.")],
            ),
        ):
            install_desktop_entry(first, launcher, system="windows", environ=environ)
            shortcut.write_bytes(b"opens the first")
            with self.assertRaises(OSError):
                install_desktop_entry(
                    second, launcher, system="windows", environ=environ
                )
            remove_desktop_entry(second, system="windows", environ=environ)
            self.assertTrue(shortcut.is_file())
            # Windows lists nothing any more, and it is still known whose it is.
            self.assertEqual([str(first.root)], list(registry.values.values()))

            remove_desktop_entry(first, system="windows", environ=environ)
        self.assertFalse(shortcut.exists())
        self.assertEqual({}, registry.values)

    def test_the_entry_of_an_older_manager_goes_with_its_shortcut(self):
        from pandrator_manager.desktop_entry import (
            install_desktop_entry,
            remove_desktop_entry,
            windows_start_menu_shortcut_path,
        )

        first = WorkspaceLayout.from_value(self.root / "first-win")
        second = WorkspaceLayout.from_value(self.root / "second-win")
        environ = {"APPDATA": str(self.root / "appdata")}
        shortcut = windows_start_menu_shortcut_path(environ=environ)
        shortcut.parent.mkdir(parents=True, exist_ok=True)

        def older_entry() -> _FakeWinReg:
            registry = _FakeWinReg()
            registry.values["InstallLocation"] = str(first.root)
            shortcut.write_bytes(b"opens the first")
            return registry

        registry = older_entry()
        with mock.patch.dict(sys.modules, {"winreg": registry}):
            remove_desktop_entry(first, system="windows", environ=environ)
        self.assertFalse(shortcut.exists())
        self.assertEqual({}, registry.values)

        # A second installation that cannot write the shortcut does not own it.
        registry = older_entry()
        with (
            mock.patch.dict(sys.modules, {"winreg": registry}),
            mock.patch(
                "pandrator_manager.desktop_entry.write_windows_shortcut",
                side_effect=OSError("Access is denied."),
            ),
        ):
            with self.assertRaises(OSError):
                install_desktop_entry(
                    second,
                    second.bin / "pandrator-manager-launcher.exe",
                    system="windows",
                    environ=environ,
                )
            remove_desktop_entry(first, system="windows", environ=environ)
            self.assertFalse(shortcut.exists())
            self.assertEqual(str(second.root), registry.values["InstallLocation"])
            shortcut.write_bytes(b"somebody else's")
            remove_desktop_entry(second, system="windows", environ=environ)
        self.assertTrue(shortcut.is_file())
        self.assertEqual({}, registry.values)

    def test_a_registration_windows_keeps_is_reported_and_still_known(self):
        from pandrator_manager.desktop_entry import (
            install_desktop_entry,
            remove_desktop_entry,
        )

        layout = WorkspaceLayout.from_value(self.root / "refused")
        environ = {"APPDATA": str(self.root / "appdata")}
        registry = _FakeWinReg()
        with (
            mock.patch.dict(sys.modules, {"winreg": registry}),
            mock.patch("pandrator_manager.desktop_entry.write_windows_shortcut"),
        ):
            install_desktop_entry(
                layout,
                layout.bin / "pandrator-manager-launcher.exe",
                system="windows",
                environ=environ,
            )
            with (
                mock.patch.object(
                    registry, "DeleteKey", side_effect=PermissionError("denied")
                ),
                self.assertRaises(PermissionError),
            ):
                remove_desktop_entry(layout, system="windows", environ=environ)
            self.assertEqual(str(layout.root), registry.values["InstallLocation"])
            remove_desktop_entry(layout, system="windows", environ=environ)
        self.assertEqual({}, registry.values)

    @unittest.skipIf(os.name == "nt", "the menu entry of Linux")
    def test_setup_writes_the_menu_entry_in_an_isolated_folder(self):
        from pandrator_manager.desktop_entry import (
            linux_desktop_entry_path,
            linux_icon_path,
        )

        workspace = self.root / "Moje książki Łukasz"
        workspace.mkdir()
        layout = WorkspaceLayout.from_value(workspace)
        runtime = LauncherRuntime(
            mode="native_launcher",
            executable=layout.bin / "pandrator-manager-launcher",
            sha256="a" * 64,
        )
        client = mock.Mock()
        client.recovery_url.return_value = "http://127.0.0.1:8098/recovery"
        env = {**os.environ, "PANDRATOR_WORKSPACE": str(workspace)}
        with (
            mock.patch.dict(os.environ, env),
            mock.patch(
                "pandrator_manager.launcher.install_stable_launcher",
                return_value=runtime,
            ),
            mock.patch(
                "pandrator_manager.tray.desktop_session_available",
                return_value=False,
            ),
            mock.patch.object(ManagerClient, "stop_older", return_value=None),
            mock.patch.object(ManagerClient, "ensure_running", return_value=client),
            mock.patch(
                "pandrator_manager.launcher.open_desktop_url", return_value=False
            ),
            mock.patch("builtins.print"),
        ):
            code = main(
                [
                    "setup",
                    "--workspace",
                    str(workspace),
                    "--no-open",
                ]
            )
        self.assertEqual(0, code)
        entry = linux_desktop_entry_path(environ=self.environ)
        icon = linux_icon_path(environ=self.environ)
        self.assertTrue(entry.is_file())
        self.assertTrue(icon.is_file())
        self.assertIn(str(runtime.executable), entry.read_text(encoding="utf-8"))


    @unittest.skipIf(os.name == "nt", "the menu entry of Linux")
    def test_an_installation_made_by_an_older_manager_keeps_working_and_gains_the_entry(self):
        from pandrator_manager.desktop_entry import linux_desktop_entry_path
        from pandrator_manager.state import ManagerStore

        workspace = self.root / "Old Work"
        workspace.mkdir()
        layout = WorkspaceLayout.from_value(workspace)
        old_source = self.root / "launcher-0.9.41"
        old_source.write_bytes(b"launcher from 0.9.41")
        new_source = self.root / "launcher-0.9.42"
        new_source.write_bytes(b"launcher from 0.9.42")
        with mock.patch.object(launcher_runtime, "__version__", "0.9.41"):
            old = install_stable_launcher(layout, source=old_source)
        ManagerStore(layout.database)
        client = mock.Mock()
        client.recovery_url.return_value = "http://127.0.0.1:8098/recovery"
        env = {**os.environ, "PANDRATOR_WORKSPACE": str(workspace)}
        with (
            mock.patch.dict(os.environ, env),
            mock.patch("pandrator_manager.launcher.__version__", "0.9.42"),
            mock.patch.object(launcher_runtime, "__version__", "0.9.42"),
            mock.patch.object(sys, "frozen", True, create=True),
            mock.patch.object(sys, "executable", str(new_source)),
            mock.patch(
                "pandrator_manager.tray.desktop_session_available",
                return_value=False,
            ),
            mock.patch(
                "pandrator_manager.tray.configure_tray_autostart"
            ) as tray_autostart,
            mock.patch.object(ManagerClient, "stop_older", return_value=None),
            mock.patch.object(ManagerClient, "ensure_running", return_value=client),
            mock.patch(
                "pandrator_manager.launcher.open_desktop_url", return_value=False
            ),
            mock.patch("builtins.print"),
        ):
            code = main(
                ["setup", "--workspace", str(workspace), "--no-open"]
            )
        self.assertEqual(0, code)
        self.assertEqual(
            new_source.read_bytes(),
            stable_launcher_path(layout).read_bytes(),
        )
        self.assertNotEqual(old.version, "0.9.42")
        self.assertTrue(linux_desktop_entry_path(environ=self.environ).is_file())
        self.assertTrue(layout.database.is_file())
        tray_autostart.assert_not_called()


    @unittest.skipIf(os.name == "nt", "the menu entry of Linux")
    def test_refreshing_a_launcher_writes_the_menu_entry_only_once(self):
        from pandrator_manager.desktop_entry import linux_desktop_entry_path

        workspace = self.root / "refresh-entry"
        workspace.mkdir()
        layout = WorkspaceLayout.from_value(workspace)
        old_source = self.root / "refresh-old"
        old_source.write_bytes(b"old")
        new_source = self.root / "refresh-new"
        new_source.write_bytes(b"new")
        with mock.patch.object(launcher_runtime, "__version__", "0.9.41"):
            install_stable_launcher(layout, source=old_source)
        entry = linux_desktop_entry_path(environ=self.environ)
        with (
            mock.patch.object(launcher_runtime, "__version__", "0.9.42"),
            mock.patch.object(sys, "frozen", True, create=True),
            mock.patch.object(sys, "executable", str(new_source)),
        ):
            self.assertTrue(daemon._refresh_launcher_and_entry(layout))
            self.assertTrue(entry.is_file())
            self.assertEqual(
                new_source.read_bytes(),
                stable_launcher_path(layout).read_bytes(),
            )
            entry.unlink()
            self.assertFalse(daemon._refresh_launcher_and_entry(layout))
            self.assertFalse(entry.exists())

    def test_a_menu_entry_failure_during_refresh_is_only_logged(self):
        layout = WorkspaceLayout.from_value(self.root / "failure-workspace")
        layout.workspace.mkdir()
        refreshed = LauncherRuntime(
            mode="native_launcher",
            executable=self.root / "refreshed-launcher",
            sha256="a" * 64,
        )
        with (
            mock.patch.object(
                daemon, "refresh_stable_launcher", return_value=refreshed
            ),
            mock.patch(
                "pandrator_manager.desktop_entry.install_desktop_entry",
                side_effect=RuntimeError("menu entry failed"),
            ),
            self.assertLogs("root", level="WARNING") as logs,
        ):
            self.assertTrue(daemon._refresh_launcher_and_entry(layout))
        self.assertTrue(
            any("menu entry failed" in line for line in logs.output),
            logs.output,
        )


if __name__ == "__main__":
    unittest.main()
