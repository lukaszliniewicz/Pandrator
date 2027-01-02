import hashlib
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import certifi
import psutil

from pandrator_manager.application import create_application
from pandrator_manager.artifacts import (
    ArtifactDownloader,
    ArtifactSpec,
    SafeExtractor,
)
from pandrator_manager.cli import main as manager_cli_main
from pandrator_manager.components import ComponentRegistry, builtin_registry
from pandrator_manager.components import host as host_probe
from pandrator_manager.components.builtin import (
    BUILTIN_COMPONENTS,
    AudioCppComponentDriver,
    MarkerComponentDriver,
    sentence_model_cached,
)
from pandrator_manager.components.host import resolve_auto_compute
from pandrator_manager.context import CancellationToken, ManagerContext, WorkspaceLayout
from pandrator_manager.environments import (
    PIXI_VERSION,
    PixiAsset,
    PixiBootstrapper,
    pixi_asset_for,
    pixi_executable,
)
from pandrator_manager.errors import (
    CancellationRequested,
    ConflictError,
    ManagerError,
    RevisionConflict,
    UnsafePathError,
)
from pandrator_manager.launcher_runtime import stable_launcher_path
from pandrator_manager.legacy import LegacyImporter
from pandrator_manager.legacy_data import (
    legacy_data_inventory,
    reconcile_legacy_data,
    rollback_legacy_data,
)
from pandrator_manager.models import (
    ComponentDefinition,
    ComponentInspection,
    ComponentState,
    ComputeVariant,
    DesiredComponentState,
    OperationKind,
    OperationRecord,
    OperationState,
    ResolvedComponentState,
)
from pandrator_manager.network import private_network_candidates
from pandrator_manager.processes import CommandRunner, CommandSpec
from pandrator_manager.runtime_specs import component_runtime_spec
from pandrator_manager.state import ManagerStore
from pandrator_manager.state import migrations as state_migrations


def _installed_workspace(directory: str | Path) -> WorkspaceLayout:
    layout = WorkspaceLayout.from_value(directory)
    layout.database.parent.mkdir(parents=True, exist_ok=True)
    layout.database.touch()
    return layout


class WorkspaceLayoutTests(unittest.TestCase):
    def test_xtts_builtin_is_pinned_to_lifecycle_wrapper_revision(self):
        xtts = next(item for item in BUILTIN_COMPONENTS if item.id == "xtts")
        self.assertEqual(
            "cbac060809581168dabfe99a947dc438556dc1f3",
            xtts.source_revision,
        )

    def test_layout_uses_distinct_owned_and_user_data_zones(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = WorkspaceLayout.from_value(directory)
            layout.ensure_base_directories()
            self.assertEqual(layout.root, Path(directory).resolve() / "Pandrator")
            self.assertNotIn(layout.data, layout.owned_roots)
            self.assertTrue(layout.database.parent.is_dir())
            self.assertTrue(layout.data.is_dir())

    def test_path_boundary_rejects_parent_escape_and_owned_root_itself(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = WorkspaceLayout.from_value(directory)
            with self.assertRaises(UnsafePathError):
                layout.require_within(layout.services / ".." / ".." / "outside")
            with self.assertRaises(UnsafePathError):
                layout.require_within(layout.services)
            self.assertEqual(
                layout.require_within(layout.services / "xtts"),
                layout.services / "xtts",
            )


class ManagerMcpConfigCliTests(unittest.TestCase):
    def test_mcp_config_without_a_credential_prints_the_line_for_the_bridge(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = _installed_workspace(directory)
            runtime = Path(directory) / "runtime-python"
            runtime.touch()
            line = "claude mcp add --scope user pandrator -- launcher mcp-stdio"
            answer = json.dumps({"text": line, "file": None, "after": "Start it again."})
            output = StringIO()
            error = StringIO()
            with (
                mock.patch(
                    "pandrator_manager.cli.ManagerClient.ensure_running",
                    return_value=SimpleNamespace(layout=layout),
                ),
                mock.patch("pandrator_manager.cli.runtime_python", return_value=runtime),
                mock.patch("pandrator_manager.cli.application_root", return_value=layout.root),
                mock.patch(
                    "pandrator_manager.cli.subprocess.run",
                    return_value=SimpleNamespace(returncode=0, stdout=answer, stderr=""),
                ) as run,
                redirect_stdout(output),
                redirect_stderr(error),
            ):
                result = manager_cli_main(["--workspace", directory, "mcp-config", "claude-code"])

        self.assertEqual(0, result, error.getvalue())
        self.assertEqual(line + "\n", output.getvalue())
        self.assertIn("Start it again.", error.getvalue())
        command = run.call_args.args[0]
        self.assertEqual("bridge-config", command[3])
        self.assertNotIn("--include-credential", command)
        self.assertEqual("mcp-stdio", command[-1])

    def test_mcp_config_uses_the_private_application_runtime(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = _installed_workspace(directory)
            runtime = Path(directory) / "runtime-python"
            runtime.touch()
            rendered = "[mcp_servers.pandrator]\nurl = 'http://127.0.0.1:8099/mcp'\n"
            completed = subprocess.CompletedProcess(
                args=(),
                returncode=0,
                stdout=rendered,
                stderr="",
            )
            output = StringIO()
            with (
                mock.patch(
                    "pandrator_manager.cli.ManagerClient.ensure_running",
                    return_value=mock.Mock(layout=layout),
                ),
                mock.patch(
                    "pandrator_manager.cli.runtime_python",
                    return_value=runtime,
                ),
                mock.patch(
                    "pandrator_manager.cli.application_root",
                    return_value=Path(directory),
                ),
                mock.patch(
                    "pandrator_manager.cli.subprocess.run",
                    return_value=completed,
                ) as run,
                redirect_stdout(output),
            ):
                result = manager_cli_main(
                    [
                        "--workspace",
                        directory,
                        "mcp-config",
                        "codex",
                        "--include-credential",
                    ]
                )

        self.assertEqual(0, result)
        self.assertEqual(rendered, output.getvalue())
        command = run.call_args.args[0]
        self.assertEqual(str(runtime), command[0])
        self.assertIn("managed-host-config", command)
        self.assertIn(str(layout.workspace), command)
        self.assertNotIn("Authorization", " ".join(command))

    def test_mcp_paths_wraps_the_managed_target_without_target_plumbing(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = _installed_workspace(directory)
            layout.mcp_configuration.parent.mkdir(parents=True, exist_ok=True)
            layout.mcp_configuration.write_text("{}", encoding="utf-8")
            source = Path(directory) / "Downloads"
            with (
                mock.patch(
                    "pandrator_manager.cli.ManagerClient.ensure_running",
                    return_value=mock.Mock(layout=layout),
                ),
                mock.patch(
                    "pandrator_manager.cli._run_application_mcp",
                    return_value='{"saved": true}\n',
                ) as run,
                redirect_stdout(StringIO()),
            ):
                result = manager_cli_main(
                    [
                        "--workspace",
                        directory,
                        "mcp-paths",
                        "source-add",
                        "downloads",
                        str(source),
                    ]
                )

        self.assertEqual(0, result)
        self.assertEqual(
            (
                "target",
                "--config",
                str(layout.mcp_configuration),
                "source-root-add",
                "managed-local",
                "downloads",
                str(source.resolve()),
            ),
            run.call_args.args[1],
        )

    def test_mcp_config_claude_desktop_prints_a_program_without_a_key(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = _installed_workspace(directory)
            output = StringIO()
            error = StringIO()
            with (
                mock.patch(
                    "pandrator_manager.cli.ManagerClient.ensure_running",
                    return_value=mock.Mock(layout=layout),
                ),
                redirect_stdout(output),
                redirect_stderr(error),
            ):
                result = manager_cli_main(
                    [
                        "--workspace",
                        directory,
                        "mcp-config",
                        "claude-desktop",
                    ]
                )

        self.assertEqual(0, result, error.getvalue())
        payload = json.loads(output.getvalue())
        self.assertEqual(
            {
                "mcpServers": {
                    "pandrator": {
                        "command": sys.executable,
                        "args": [
                            "-m",
                            "pandrator_manager",
                            "--workspace",
                            str(layout.workspace),
                            "mcp-stdio",
                        ],
                    }
                }
            },
            payload,
        )
        self.assertNotIn("Authorization", output.getvalue())
        self.assertNotIn("Bearer", output.getvalue())

    def test_mcp_config_claude_desktop_uses_the_packaged_stable_launcher(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = _installed_workspace(directory)
            launcher = stable_launcher_path(layout)
            launcher.parent.mkdir(parents=True)
            launcher.write_text("", encoding="utf-8")
            output = StringIO()
            with (
                mock.patch(
                    "pandrator_manager.cli.ManagerClient.ensure_running",
                    return_value=mock.Mock(layout=layout),
                ),
                mock.patch.object(sys, "frozen", True, create=True),
                redirect_stdout(output),
            ):
                result = manager_cli_main(
                    ["--workspace", directory, "mcp-config", "claude-desktop"]
                )

        self.assertEqual(0, result)
        payload = json.loads(output.getvalue())
        self.assertEqual(
            str(launcher),
            payload["mcpServers"]["pandrator"]["command"],
        )
        self.assertEqual(
            [
                "--workspace",
                str(layout.workspace),
                "mcp-stdio",
            ],
            payload["mcpServers"]["pandrator"]["args"],
        )

    def test_mcp_config_cursor_and_vscode_request_the_http_entries(self):
        for host in ("cursor", "vscode"):
            with tempfile.TemporaryDirectory() as directory:
                layout = _installed_workspace(directory)
                rendered = '{"mcpServers": {"pandrator": {}}}\n'
                completed = subprocess.CompletedProcess(
                    args=(),
                    returncode=0,
                    stdout=rendered,
                    stderr="",
                )
                output = StringIO()
                with (
                    mock.patch(
                        "pandrator_manager.cli.ManagerClient.ensure_running",
                        return_value=mock.Mock(layout=layout),
                    ),
                    mock.patch(
                        "pandrator_manager.cli.subprocess.run",
                        return_value=completed,
                    ) as run,
                    redirect_stdout(output),
                ):
                    result = manager_cli_main(
                        [
                            "--workspace",
                            directory,
                            "mcp-config",
                            host,
                            "--include-credential",
                        ]
                    )
                self.assertEqual(0, result)
                self.assertEqual(rendered, output.getvalue())
                command = run.call_args.args[0]
                self.assertIn("managed-host-config", command)
                self.assertIn(host, command)
                self.assertIn("--include-credential", command)

    def test_mcp_stdio_without_an_install_says_so_on_stderr_only(self):
        with tempfile.TemporaryDirectory() as directory:
            output = StringIO()
            error = StringIO()
            with redirect_stdout(output), redirect_stderr(error):
                result = manager_cli_main(["--workspace", directory, "mcp-stdio"])
            self.assertEqual(2, result)
            self.assertEqual("", output.getvalue())
            lines = error.getvalue().strip().splitlines()
            self.assertEqual(1, len(lines))
            self.assertIn("not installed or has not been started", lines[0])

    @unittest.skipIf(os.name == "nt", "Windows runs the server as a child.")
    def test_mcp_stdio_replaces_the_process_with_the_managed_server(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = WorkspaceLayout.from_value(directory)
            python = layout.root / ".pixi" / "envs" / "default" / "bin" / "python"
            python.parent.mkdir(parents=True)
            python.write_text("", encoding="utf-8")
            layout.mcp_configuration.parent.mkdir(parents=True, exist_ok=True)
            layout.mcp_configuration.write_text("{}", encoding="utf-8")
            calls = []

            def fake_execve(path, argv, environment):
                calls.append((path, argv, environment))
                raise SystemExit(0)

            output = StringIO()
            with (
                mock.patch(
                    "pandrator_manager.cli.os.execve",
                    side_effect=fake_execve,
                ),
                mock.patch("pandrator_manager.cli.os.chdir") as chdir,
                mock.patch(
                    "pandrator_manager.cli.application_root",
                    return_value=layout.root,
                ),
                redirect_stdout(output),
            ):
                with self.assertRaises(SystemExit):
                    manager_cli_main(["--workspace", directory, "mcp-stdio"])

            self.assertEqual("", output.getvalue())
            chdir.assert_called_once_with(layout.root)
            self.assertEqual(1, len(calls))
            path, argv, environment = calls[0]
            self.assertEqual(str(python), path)
            self.assertEqual(
                [
                    str(python),
                    "-m",
                    "pandrator_mcp",
                    "stdio",
                    "--target",
                    "managed-local",
                    "--config",
                    str(layout.mcp_configuration),
                ],
                argv,
            )
            self.assertIn("PATH", environment)

    def test_mcp_paths_list_combines_sources_with_output_readiness(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = _installed_workspace(directory)
            layout.mcp_configuration.parent.mkdir(parents=True, exist_ok=True)
            layout.mcp_configuration.write_text("{}", encoding="utf-8")
            output = StringIO()
            with (
                mock.patch(
                    "pandrator_manager.cli.ManagerClient.ensure_running",
                    return_value=mock.Mock(layout=layout),
                ),
                mock.patch(
                    "pandrator_manager.cli._run_application_mcp",
                    side_effect=(
                        '{"source_roots": [{"name": "downloads", "path": "/input"}]}',
                        (
                            '{"targets": [{"name": "managed-local", '
                            '"local_output_root_configured": true}]}'
                        ),
                    ),
                ),
                redirect_stdout(output),
            ):
                result = manager_cli_main(
                    [
                        "--workspace",
                        directory,
                        "mcp-paths",
                        "list",
                    ]
                )

        self.assertEqual(0, result)
        payload = json.loads(output.getvalue())
        self.assertEqual("downloads", payload["source_roots"][0]["name"])
        self.assertTrue(payload["output_root_configured"])


class _FakePlan:
    def model_dump(self, *, mode: str = "python") -> dict[str, object]:
        del mode
        return {"id": "fake-plan"}


class _FakeManagerClient:
    """Answer the CLI's read and plan calls without a manager daemon."""

    def __init__(self) -> None:
        self.components_calls = 0
        self.status_calls = 0
        self.plan_calls: list[dict[str, object]] = []
        self.items = [
            {
                "definition": {"id": "audio_cpp"},
                "desired": {
                    "present": True,
                    "compute": "vulkan",
                    "quantization": None,
                    "options": {
                        "models": ["kokoro_82m_q8_0"],
                        "drama3_memory": "disk",
                    },
                },
            },
            {"definition": {"id": "silero"}, "desired": None},
        ]

    def status(self) -> dict[str, object]:
        # The revision must be read before the settings it guards.
        self.status_calls += 1
        assert self.components_calls == 0
        return {"configuration_revision": 7}

    def components(self) -> list[dict[str, object]]:
        self.components_calls += 1
        return self.items

    def create_plan(self, kind, desired, **kwargs) -> _FakePlan:
        self.plan_calls.append({"kind": kind, "desired": desired, **kwargs})
        return _FakePlan()


class ManagerCliOpenTests(unittest.TestCase):
    def _opened(self, state: str) -> str:
        client = mock.Mock()
        client.services.return_value = [
            {
                "id": "pandrator.api",
                "endpoint": "http://127.0.0.1:8097",
                "health": {"state": state},
            }
        ]
        client.recovery_url.return_value = "http://127.0.0.1:8098/recovery"
        with tempfile.TemporaryDirectory() as directory:
            _installed_workspace(directory)
            with (
                mock.patch(
                    "pandrator_manager.cli.ManagerClient.ensure_running",
                    return_value=client,
                ),
                mock.patch("pandrator_manager.cli.open_desktop_url", return_value=True) as opened,
                redirect_stdout(StringIO()),
            ):
                self.assertEqual(0, manager_cli_main(["--workspace", directory, "open"]))
        return opened.call_args.args[0]

    def test_open_goes_to_a_slow_application(self):
        self.assertEqual("http://127.0.0.1:8097", self._opened("degraded"))
        self.assertEqual("http://127.0.0.1:8098/recovery", self._opened("unhealthy"))


class ManagerCliStoredSettingsTests(unittest.TestCase):
    def _run(self, *arguments: str) -> tuple[_FakeManagerClient, dict]:
        with tempfile.TemporaryDirectory() as directory:
            _installed_workspace(directory)
            client = _FakeManagerClient()
            output = StringIO()
            with (
                mock.patch(
                    "pandrator_manager.cli.ManagerClient.ensure_running",
                    return_value=client,
                ),
                redirect_stdout(output),
            ):
                result = manager_cli_main(["--workspace", directory, "--json", *arguments])

        self.assertEqual(0, result)
        self.assertEqual(1, len(client.plan_calls))
        desired = client.plan_calls[0]["desired"]
        self.assertIsInstance(desired, dict)
        return client, desired

    def test_update_keeps_the_stored_settings(self):
        client, desired = self._run("update", "--component", "audio_cpp")

        stored = client.items[0]["desired"]
        self.assertIsInstance(stored, dict)
        state = desired["audio_cpp"]
        self.assertEqual(ComputeVariant.VULKAN, state.compute)
        self.assertIsNone(state.quantization)
        self.assertEqual(stored["options"], state.options)
        self.assertIsNot(stored["options"], state.options)
        self.assertTrue(state.present)

    def test_update_takes_the_given_compute_and_keeps_the_stored_options(self):
        client, desired = self._run("update", "--component", "audio_cpp:cpu")

        stored = client.items[0]["desired"]
        self.assertIsInstance(stored, dict)
        state = desired["audio_cpp"]
        self.assertEqual(ComputeVariant.CPU, state.compute)
        self.assertEqual(stored["options"], state.options)
        self.assertTrue(state.present)

    def test_update_of_pandrator_leaves_it_running_or_stopped_as_it_was(self):
        _client, desired = self._run("update", "--component", "pandrator")

        # The plan restarts one that runs, unless it is told not to.
        self.assertEqual({"start_after_install": False}, desired["pandrator"].options)

    def test_repair_overrides_a_stored_stop_after_install_choice_for_pandrator(self):
        client = _FakeManagerClient()
        client.items.append(
            {
                "definition": {"id": "pandrator"},
                "desired": {
                    "present": True,
                    "compute": "cpu",
                    "quantization": None,
                    "options": {"start_after_install": False},
                },
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            _installed_workspace(directory)
            output = StringIO()
            with (
                mock.patch(
                    "pandrator_manager.cli.ManagerClient.ensure_running",
                    return_value=client,
                ),
                redirect_stdout(output),
            ):
                result = manager_cli_main(
                    [
                        "--workspace",
                        directory,
                        "--json",
                        "repair",
                        "--component",
                        "pandrator",
                    ]
                )
        self.assertEqual(0, result)
        desired = client.plan_calls[0]["desired"]
        self.assertTrue(desired["pandrator"].options["start_after_install"])

    def test_install_without_stored_state_keeps_the_auto_default(self):
        _client, desired = self._run("install", "--component", "silero")

        state = desired["silero"]
        self.assertEqual(ComputeVariant.AUTO, state.compute)
        self.assertIsNone(state.quantization)
        self.assertEqual({}, state.options)
        self.assertTrue(state.present)

    def test_stored_settings_are_planned_against_the_revision_they_came_from(self):
        client, _desired = self._run("update", "--component", "audio_cpp")

        self.assertEqual(1, client.status_calls)
        self.assertEqual(7, client.plan_calls[0]["expected_revision"])

    def test_a_given_expected_revision_is_kept(self):
        client, _desired = self._run(
            "update", "--component", "audio_cpp", "--expected-revision", "3"
        )

        self.assertEqual(0, client.status_calls)
        self.assertEqual(3, client.plan_calls[0]["expected_revision"])

    def test_remove_never_asks_for_the_stored_state(self):
        client, desired = self._run("remove", "--component", "audio_cpp")

        self.assertEqual(0, client.components_calls)
        self.assertEqual(0, client.status_calls)
        self.assertIsNone(client.plan_calls[0]["expected_revision"])
        state = desired["audio_cpp"]
        self.assertFalse(state.present)
        self.assertEqual(ComputeVariant.AUTO, state.compute)
        self.assertEqual({}, state.options)


class StoredSettingsInspectionTests(unittest.TestCase):
    def test_unusable_stored_settings_do_not_hide_the_other_components(self):
        # A model this Manager no longer offers, or a GPU backend that went
        # away, makes the stored settings fail to resolve. The components list
        # (the Manager page, `list`, and the CLI's update of any component)
        # must still answer; planning those settings must still be refused.
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            stored = DesiredComponentState(
                compute=ComputeVariant.CPU,
                options={"models": ["retired_model_q8_0"]},
            )
            application.store.save_component(
                ComponentInspection(component_id="audio_cpp", state=ComponentState.ABSENT),
                desired=stored,
            )

            items = {item["definition"]["id"]: item for item in application.list_components()}
            self.assertIn("silero", items)
            audio_cpp = items["audio_cpp"]
            self.assertEqual(["retired_model_q8_0"], audio_cpp["desired"]["options"]["models"])
            self.assertIsNone(audio_cpp["inspection"]["resolved"])
            self.assertTrue(
                any(
                    problem.startswith("The stored settings cannot be used: ")
                    and "retired_model_q8_0" in problem
                    for problem in audio_cpp["inspection"]["problems"]
                )
            )

            with self.assertRaises(ValueError):
                application.plan(
                    kind=OperationKind.UPDATE,
                    desired={"audio_cpp": stored},
                    persist=False,
                )
            application.plan(
                kind=OperationKind.INSTALL,
                desired={"silero": DesiredComponentState()},
                persist=False,
            )


class StateStoreTests(unittest.TestCase):
    def test_wal_mode_is_configured_at_initialization_not_each_read(self):
        with tempfile.TemporaryDirectory() as directory:
            statements: list[str] = []
            real_connect = sqlite3.connect

            def tracked_connect(*args, **kwargs):
                connection = real_connect(*args, **kwargs)
                connection.set_trace_callback(statements.append)
                return connection

            with mock.patch(
                "pandrator_manager.state.store.sqlite3.connect",
                side_effect=tracked_connect,
            ):
                store = ManagerStore(Path(directory) / "manager.sqlite3")
                self.assertTrue(any("PRAGMA journal_mode=WAL" in item for item in statements))
                statements.clear()

                store.configuration_revision()

            self.assertFalse(any("PRAGMA journal_mode" in item for item in statements))

    def test_schema_and_typed_state_survive_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "manager.sqlite3"
            store = ManagerStore(database)
            application = create_application(
                directory,
                registry=builtin_registry(),
            )
            inspection = application.planner.inspect(
                "fish_speech",
                DesiredComponentState(compute=ComputeVariant.CPU),
            )
            revision = store.save_component(
                inspection,
                desired=DesiredComponentState(compute=ComputeVariant.CPU),
                bump_revision=True,
            )
            reopened = ManagerStore(database)
            desired, persisted = reopened.component_records()["fish_speech"]
            self.assertEqual(revision, 1)
            self.assertEqual(reopened.schema_version(), 6)
            self.assertEqual(reopened.configuration_revision(), 1)
            assert desired is not None
            self.assertEqual(desired.compute, ComputeVariant.CPU)
            self.assertEqual(persisted.component_id, "fish_speech")

    def test_start_prunes_old_answers_and_unreferenced_expired_plans(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            store = application.store
            old_plan = application.plan(
                kind=OperationKind.INSTALL,
                desired={"silero": DesiredComponentState()},
            )
            referenced = application.plan(
                kind=OperationKind.INSTALL,
                desired={"silero": DesiredComponentState()},
            )
            current = application.plan(
                kind=OperationKind.INSTALL,
                desired={"silero": DesiredComponentState()},
            )
            now = time.time()
            record = OperationRecord(
                id="kept-operation",
                plan_id=referenced.id,
                kind=OperationKind.INSTALL,
                state=OperationState.FAILED,
            )
            with store.transaction(write=True) as connection:
                connection.execute(
                    "UPDATE plans SET expires_at=? WHERE plan_id IN (?, ?)",
                    (now - 60, old_plan.id, referenced.id),
                )
                connection.execute(
                    """
                    INSERT INTO operations(
                        operation_id, plan_id, kind, state, record_json,
                        created_at, updated_at, finished_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.id,
                        referenced.id,
                        record.kind.value,
                        record.state.value,
                        record.model_dump_json(),
                        now,
                        now,
                        now,
                    ),
                )
                for key, created in (
                    ("old-answer", now - 86401),
                    ("new-answer", now - 10),
                ):
                    connection.execute(
                        """
                        INSERT INTO api_idempotency(
                            idempotency_key, request_digest, status_code,
                            response_json, created_at
                        ) VALUES (?, ?, 200, ?, ?)
                        """,
                        (key, "digest", "{}", created),
                    )

            reopened = create_application(directory)
            with reopened.store.transaction() as connection:
                plans = {row["plan_id"] for row in connection.execute("SELECT plan_id FROM plans")}
                answers = {
                    row["idempotency_key"]
                    for row in connection.execute("SELECT idempotency_key FROM api_idempotency")
                }
            self.assertNotIn(old_plan.id, plans)
            self.assertIn(referenced.id, plans)
            self.assertIn(current.id, plans)
            self.assertEqual(answers, {"new-answer"})

    def test_old_stored_task_fields_keep_operations_and_plans_readable(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            plan = application.plan(
                kind=OperationKind.INSTALL,
                desired={"silero": DesiredComponentState()},
            )
            record = OperationRecord(
                id="old-operation",
                plan_id=plan.id,
                kind=OperationKind.INSTALL,
                state=OperationState.FAILED,
            )
            plan_data = plan.model_dump(mode="json")
            for task in plan_data["tasks"]:
                task.update(
                    {
                        "cancellation_boundary": False,
                        "expected_outputs": ["old output"],
                        "verification": {"strategy": "old"},
                        "rollback": {"strategy": "old"},
                    }
                )
            task = plan.tasks[0]
            task_data = task.model_dump(mode="json")
            task_data.update(
                {
                    "cancellation_boundary": False,
                    "expected_outputs": ["old output"],
                    "verification": {"strategy": "old"},
                    "rollback": {"strategy": "old"},
                }
            )
            now = time.time()
            with application.store.transaction(write=True) as connection:
                connection.execute(
                    "UPDATE plans SET plan_json=? WHERE plan_id=?",
                    (json.dumps(plan_data), plan.id),
                )
                connection.execute(
                    """
                    INSERT INTO operations(
                        operation_id, plan_id, kind, state, record_json,
                        created_at, updated_at, finished_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.id,
                        plan.id,
                        record.kind.value,
                        record.state.value,
                        record.model_dump_json(),
                        now,
                        now,
                        now,
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO operation_tasks(
                        operation_id, task_id, ordinal, state, task_json
                    ) VALUES (?, ?, 0, 'pending', ?)
                    """,
                    (record.id, task.id, json.dumps(task_data)),
                )

            reopened = create_application(directory)
            listed = reopened.store.list_operations()
            self.assertEqual([record.id], [item.id for item in listed])
            loaded = reopened.store.operation_tasks(record.id)
            self.assertEqual(task.id, loaded[0].task.id)
            loaded_plan = reopened.store.get_plan(plan.id)
            self.assertEqual(task.id, loaded_plan.tasks[0].id)
            self.assertNotIn("cancellation_boundary", loaded_plan.tasks[0].model_dump())

    def test_version_four_database_gains_browser_and_automation_state(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "manager.sqlite3"
            original = ManagerStore(database)
            with original.transaction(write=True) as connection:
                connection.execute(
                    "INSERT INTO settings(key, value_json, updated_at) VALUES (?, ?, ?)",
                    ("migration-fixture", '{"preserved": true}', 0.0),
                )
            with closing(sqlite3.connect(database)) as connection:
                connection.execute("DROP TABLE browser_sessions")
                connection.execute("DROP TABLE automation_enrollment_grants")
                connection.execute("DROP TABLE automation_tokens")
                connection.execute("DROP TABLE automation_clients")
                connection.execute("DELETE FROM schema_migrations WHERE version IN (5, 6)")
                connection.commit()

            migrated = ManagerStore(database)
            with migrated.transaction() as connection:
                table = connection.execute(
                    """
                    SELECT name FROM sqlite_master
                    WHERE type='table' AND name='browser_sessions'
                    """
                ).fetchone()
                automation_table = connection.execute(
                    """
                    SELECT name FROM sqlite_master
                    WHERE type='table' AND name='automation_clients'
                    """
                ).fetchone()

            self.assertEqual(6, migrated.schema_version())
            self.assertIsNotNone(table)
            self.assertIsNotNone(automation_table)
            self.assertEqual(
                {"preserved": True},
                migrated.setting("migration-fixture"),
            )

    def test_manager_migrations_are_one_transaction(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "manager.sqlite3"
            connection = sqlite3.connect(database, isolation_level=None)
            try:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("BEGIN IMMEDIATE")
                state_migrations.migrate(connection)
                self.assertTrue(connection.in_transaction)
            finally:
                connection.close()
            with closing(sqlite3.connect(database)) as reopened:
                tables = {
                    row[0]
                    for row in reopened.execute("SELECT name FROM sqlite_master WHERE type='table'")
                }
            self.assertNotIn("settings", tables)
            self.assertNotIn("schema_migrations", tables)

    def test_a_migration_interrupted_after_its_first_statement_can_be_repeated(self):
        class Killed(BaseException):
            pass

        original = state_migrations.MIGRATIONS

        def interrupted(connection):
            connection.execute(
                """
                CREATE TABLE automation_clients (
                    client_id TEXT PRIMARY KEY,
                    client_name TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    manager_instance_id TEXT NOT NULL,
                    application_instance_id TEXT NOT NULL,
                    canonical_application_origin TEXT NOT NULL,
                    canonical_recovery_origin TEXT NOT NULL,
                    scopes_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    last_used_at REAL,
                    revoked_at REAL
                )
                """
            )
            raise Killed()

        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "manager.sqlite3"
            state_migrations.MIGRATIONS = tuple(
                (version, interrupted if version == 6 else migration)
                for version, migration in original
            )
            try:
                with self.assertRaises(Killed):
                    ManagerStore(database)
            finally:
                state_migrations.MIGRATIONS = original
            store = ManagerStore(database)
            self.assertEqual(store.schema_version(), 6)
            with closing(sqlite3.connect(database)) as connection:
                names = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
            self.assertIn("automation_clients", names)
            self.assertIn("automation_tokens", names)

    def test_idempotency_rejects_reusing_a_key_for_another_request(self):
        from pandrator_manager.models import OperationRecord, OperationState

        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            plan = application.plan(
                kind=OperationKind.INSTALL,
                desired={"silero": DesiredComponentState()},
            )
            record = OperationRecord(
                id="operation-one",
                plan_id=plan.id,
                kind=OperationKind.INSTALL,
                state=OperationState.QUEUED,
            )
            created, is_new = application.store.begin_operation(
                plan,
                record,
                idempotency_key="stable-key",
                request_payload={"plan_id": plan.id},
                now=plan.created_at,
                actual_revision=application.store.configuration_revision(),
            )
            repeated, repeated_is_new = application.store.begin_operation(
                plan,
                record,
                idempotency_key="stable-key",
                request_payload={"plan_id": plan.id},
                now=plan.created_at,
                actual_revision=application.store.configuration_revision(),
            )
            self.assertTrue(is_new)
            self.assertFalse(repeated_is_new)
            self.assertEqual(created.id, repeated.id)
            with self.assertRaisesRegex(Exception, "different request"):
                application.store.begin_operation(
                    plan,
                    record,
                    idempotency_key="stable-key",
                    request_payload={"plan_id": "different"},
                    now=plan.created_at,
                    actual_revision=application.store.configuration_revision(),
                )

    def test_begin_operation_replays_idempotently_and_blocks_new_plan(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            first_plan = application.plan(
                kind=OperationKind.INSTALL,
                desired={"silero": DesiredComponentState()},
            )
            first, created = application.submit_operation(
                plan_id=first_plan.id,
                plan_digest=first_plan.digest,
                accepted_confirmations=(),
                idempotency_key="first-operation",
            )
            self.assertTrue(created)
            replay, replayed = application.submit_operation(
                plan_id=first_plan.id,
                plan_digest=first_plan.digest,
                accepted_confirmations=(),
                idempotency_key="first-operation",
            )
            self.assertFalse(replayed)
            self.assertEqual(first.id, replay.id)

            second_plan = application.plan(
                kind=OperationKind.INSTALL,
                desired={"fish_speech": DesiredComponentState()},
            )
            with self.assertRaises(ConflictError) as raised:
                application.submit_operation(
                    plan_id=second_plan.id,
                    plan_digest=second_plan.digest,
                    accepted_confirmations=(),
                    idempotency_key="second-operation",
                )
            self.assertEqual(
                first.id,
                (raised.exception.details or {}).get("active_operation_id"),
            )
            with application.store.transaction() as connection:
                consumed = connection.execute(
                    "SELECT consumed_at FROM plans WHERE plan_id=?",
                    (second_plan.id,),
                ).fetchone()["consumed_at"]
            self.assertIsNone(consumed)


class RegistryAndPlanningTests(unittest.TestCase):
    def test_this_computer_is_looked_at_again_after_two_minutes(self):
        now = [100.0]
        context = ManagerContext(
            layout=WorkspaceLayout.from_value("fixture"),
            system="Linux",
            architecture="x86_64",
            environment={},
            clock=SimpleNamespace(time=lambda: now[0], monotonic=lambda: now[0]),
        )
        definition = builtin_registry().definition("qwen_tts")
        with (
            mock.patch("pandrator_manager.components.host._graphics_descriptions", return_value=()),
            mock.patch(
                "pandrator_manager.components.host.shutil.which", return_value=None
            ) as which,
            mock.patch(
                "pandrator_manager.components.host.ctypes.util.find_library", return_value=None
            ) as library,
        ):
            for _ in range(3):
                resolve_auto_compute(context, definition)
                resolve_auto_compute(context.with_event_sink(context.event_sink), definition)
            self.assertEqual(1, library.call_count)
            asked = which.call_count
            now[0] += 121
            resolve_auto_compute(context, definition)
        self.assertEqual(2, library.call_count)
        self.assertGreater(which.call_count, asked)

    def test_legacy_amd_adapter_disables_automatic_vulkan(self):
        definition = builtin_registry().definition("qwen_tts")
        context = ManagerContext(
            layout=WorkspaceLayout.from_value("fixture"),
            system="Windows",
            architecture="AMD64",
            environment={"SystemRoot": r"C:\Windows"},
        )
        with (
            mock.patch(
                "pandrator_manager.components.host._graphics_descriptions",
                return_value=(
                    (
                        "AMD Radeon(TM) Vega 8 Graphics "
                        r"PCI\VEN_1002&DEV_15DD"
                    ),
                ),
            ),
            mock.patch(
                "pandrator_manager.components.host.shutil.which",
                return_value=None,
            ),
            mock.patch(
                "pandrator_manager.components.host.Path.is_file",
                return_value=True,
            ),
        ):
            resolved = resolve_auto_compute(context, definition)

        self.assertEqual(ComputeVariant.CPU, resolved)

    def test_polaris_display_is_not_masked_by_its_amd_audio_function(self):
        definition = builtin_registry().definition("qwen_tts")
        context = ManagerContext(
            layout=WorkspaceLayout.from_value("fixture"),
            system="Linux",
            architecture="x86_64",
            environment={},
        )
        with (
            mock.patch(
                "pandrator_manager.components.host._graphics_descriptions",
                return_value=(
                    (
                        "03:00.0 VGA compatible controller: Advanced Micro Devices, Inc. "
                        "[AMD/ATI] Ellesmere [Radeon RX 470/480/570/570X/580/580X/590]"
                    ),
                    (
                        "03:00.1 Audio device: Advanced Micro Devices, Inc. [AMD/ATI] "
                        "Ellesmere HDMI Audio"
                    ),
                ),
            ),
            mock.patch(
                "pandrator_manager.components.host.shutil.which",
                return_value=None,
            ),
            mock.patch(
                "pandrator_manager.components.host.ctypes.util.find_library",
                return_value="libvulkan.so.1",
            ),
        ):
            resolved = resolve_auto_compute(context, definition)

        self.assertEqual(ComputeVariant.VULKAN, resolved)

    def test_qwen_auto_uses_q8_vulkan_but_avoids_f16_on_polaris(self):
        registry = builtin_registry()
        definition = registry.definition("qwen_tts")
        driver = registry.driver("qwen_tts")
        context = ManagerContext(
            layout=WorkspaceLayout.from_value("fixture"),
            system="Linux",
            architecture="x86_64",
            environment={},
        )
        descriptions = (
            (
                "03:00.0 VGA compatible controller: Advanced Micro Devices, Inc. "
                "[AMD/ATI] Ellesmere [Radeon RX 470/480/570/570X/580/580X/590]"
            ),
            ("03:00.1 Audio device: Advanced Micro Devices, Inc. [AMD/ATI] Ellesmere HDMI Audio"),
        )
        with (
            mock.patch(
                "pandrator_manager.components.host._graphics_descriptions",
                return_value=descriptions,
            ),
            mock.patch(
                "pandrator_manager.components.host.shutil.which",
                return_value=None,
            ),
            mock.patch(
                "pandrator_manager.components.host.ctypes.util.find_library",
                return_value="libvulkan.so.1",
            ),
        ):
            q8 = driver.resolve(
                context,
                definition,
                DesiredComponentState(
                    compute=ComputeVariant.AUTO,
                    quantization="q8_0",
                ),
            )
            f16 = driver.resolve(
                context,
                definition,
                DesiredComponentState(
                    compute=ComputeVariant.AUTO,
                    quantization="f16",
                ),
            )

        self.assertEqual(ComputeVariant.VULKAN, q8.compute)
        self.assertEqual(ComputeVariant.CPU, f16.compute)

    def test_local_speech_catalogue_matches_runtime_model_contracts(self):
        registry = builtin_registry()
        qwen = registry.definition("qwen_tts")
        qwen_initial = next(
            option for option in qwen.install_options if option.key == "initial_model"
        )
        self.assertEqual(
            ["base", "customvoice"],
            [choice.value for choice in qwen_initial.choices],
        )

        fish = registry.definition("fish_speech")
        fish_quantization = next(
            option for option in fish.install_options if option.key == "quantization"
        )
        self.assertIn(
            "q3_k",
            {choice.value for choice in fish_quantization.choices},
        )

        chatterbox = registry.definition("chatterbox")
        self.assertEqual(
            {
                "chatterbox-turbo",
                "chatterbox-multilingual",
                "chatterbox-en",
            },
            {model.id for model in chatterbox.models},
        )

    def test_qwen_legacy_model_choices_resolve_to_service_cli_values(self):
        registry = builtin_registry()
        definition = registry.definition("qwen_tts")
        driver = registry.driver("qwen_tts")
        context = ManagerContext(
            layout=WorkspaceLayout.from_value("fixture"),
            system="Linux",
            architecture="x86_64",
            environment={},
        )

        customvoice = driver.resolve(
            context,
            definition,
            DesiredComponentState(
                compute=ComputeVariant.CPU,
                quantization="q8_0",
                options={
                    "initial_model": "custom_voice",
                    "model_size": "1.7b",
                },
            ),
        )
        both = driver.resolve(
            context,
            definition,
            DesiredComponentState(
                compute=ComputeVariant.CPU,
                quantization="q8_0",
                options={
                    "initial_model": "both",
                    "model_size": "1.7b",
                },
            ),
        )

        self.assertEqual("customvoice", customvoice.options["initial_model"])
        self.assertEqual("base", both.options["initial_model"])

    def test_model_configuration_reaches_qwen_and_fish_bootstraps(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = WorkspaceLayout.from_value(directory)
            layout.ensure_base_directories()
            for component_id in ("qwen_tts", "fish_speech"):
                slot = layout.services / component_id / "versions" / "fixture"
                slot.mkdir(parents=True)
                (slot / "pyproject.toml").write_text("", encoding="utf-8")
                (layout.services / component_id / "current.json").write_text(
                    json.dumps({"path": str(slot)}),
                    encoding="utf-8",
                )

            qwen = component_runtime_spec(
                layout,
                "qwen_tts",
                ResolvedComponentState(
                    compute=ComputeVariant.CPU,
                    quantization="f16",
                    platform="test",
                    options={
                        "initial_model": "customvoice",
                        "model_size": "1.7b",
                    },
                ),
            )
            fish = component_runtime_spec(
                layout,
                "fish_speech",
                ResolvedComponentState(
                    compute=ComputeVariant.VULKAN,
                    quantization="q3_k",
                    platform="test",
                ),
            )

        self.assertIsNotNone(qwen)
        assert qwen is not None
        self.assertEqual(
            "customvoice",
            qwen.arguments[qwen.arguments.index("--initial-model") + 1],
        )
        self.assertEqual(
            "1.7b",
            qwen.arguments[qwen.arguments.index("--model-size") + 1],
        )
        self.assertEqual(
            "f16",
            qwen.arguments[qwen.arguments.index("--quantization") + 1],
        )
        self.assertIsNotNone(fish)
        assert fish is not None
        self.assertEqual("q3_k", fish.environment["FISHS2_MODEL_QUANT"])
        self.assertEqual("vulkan", fish.environment["FISHS2_BACKEND"])

    def test_rocm_requires_a_supported_gpu_agent_and_polaris_falls_back_to_cpu(self):
        host_probe._rocm_report.cache_clear()
        self.addCleanup(host_probe._rocm_report.cache_clear)
        definition = builtin_registry().definition("kokoro")
        context = ManagerContext(
            layout=WorkspaceLayout.from_value("fixture"),
            system="Linux",
            architecture="x86_64",
            environment={},
        )

        def executable(name):
            return "/usr/bin/rocminfo" if name == "rocminfo" else None

        with (
            mock.patch(
                "pandrator_manager.components.host.shutil.which",
                side_effect=executable,
            ),
            mock.patch(
                "pandrator_manager.components.host.ctypes.util.find_library",
                return_value=None,
            ),
            mock.patch(
                "pandrator_manager.components.host.subprocess.run",
                return_value=subprocess.CompletedProcess(
                    ["/usr/bin/rocminfo"],
                    0,
                    stdout="  Name:                    gfx803\n",
                ),
            ),
        ):
            resolved = resolve_auto_compute(context, definition)

        self.assertEqual(ComputeVariant.CPU, resolved)

    def test_rocm_auto_selection_accepts_a_supported_gpu_agent(self):
        host_probe._rocm_report.cache_clear()
        self.addCleanup(host_probe._rocm_report.cache_clear)
        definition = builtin_registry().definition("kokoro")
        context = ManagerContext(
            layout=WorkspaceLayout.from_value("fixture"),
            system="Linux",
            architecture="x86_64",
            environment={},
        )

        def executable(name):
            return "/usr/bin/rocminfo" if name == "rocminfo" else None

        with (
            mock.patch(
                "pandrator_manager.components.host.shutil.which",
                side_effect=executable,
            ),
            mock.patch(
                "pandrator_manager.components.host.ctypes.util.find_library",
                return_value=None,
            ),
            mock.patch(
                "pandrator_manager.components.host.subprocess.run",
                return_value=subprocess.CompletedProcess(
                    ["/usr/bin/rocminfo"],
                    0,
                    stdout="  Name:                    gfx1100\n",
                ),
            ),
        ):
            resolved = resolve_auto_compute(context, definition)

        self.assertEqual(ComputeVariant.ROCM, resolved)

    def test_the_slow_rocm_probe_is_asked_once_unless_it_failed(self):
        host_probe._rocm_report.cache_clear()
        self.addCleanup(host_probe._rocm_report.cache_clear)
        answers = [
            subprocess.TimeoutExpired("rocminfo", 15),
            subprocess.CompletedProcess(["rocminfo"], 0, stdout="  Name:  gfx1100\n"),
        ]
        with (
            mock.patch.object(host_probe.shutil, "which", return_value="/usr/bin/rocminfo"),
            mock.patch.object(host_probe.subprocess, "run", side_effect=answers) as run,
        ):
            found = [
                host_probe._rocm_capability(system="linux", environment={})[0] for _ in range(4)
            ]
        self.assertEqual([False, True, True, True], found)
        self.assertEqual(2, run.call_count)

    def test_builtin_registry_has_stable_components_and_unique_runtime_ownership(self):
        definitions = builtin_registry().definitions()
        self.assertEqual(len(definitions), 15)
        self.assertIn("audio_cpp", {definition.id for definition in definitions})
        self.assertIn("fish_speech", {definition.id for definition in definitions})
        ports = [definition.default_port for definition in definitions if definition.default_port]
        self.assertEqual(len(ports), len(set(ports)))

    def test_marker_inspection_reports_validated_slot_revision_only(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = WorkspaceLayout.from_value(directory)
            layout.ensure_base_directories()
            slot = layout.services / "fixture" / "versions" / "abc1234"
            slot.mkdir(parents=True)
            (slot / "marker.txt").write_text("managed", encoding="utf-8")
            (layout.services / "fixture" / "current.json").write_text(
                json.dumps(
                    {
                        "component_id": "fixture",
                        "version": "abc1234",
                        "path": str(slot),
                    }
                ),
                encoding="utf-8",
            )
            definition = ComponentDefinition(
                id="fixture",
                label="Fixture",
                source_markers=("marker.txt",),
                markers=("legacy-marker.txt",),
                compute_variants=(ComputeVariant.CPU,),
            )
            context = ManagerContext(
                layout=layout,
                system="Linux",
                architecture="x86_64",
                environment={},
            )
            inspection = MarkerComponentDriver().inspect(
                context,
                definition,
                DesiredComponentState(compute=ComputeVariant.CPU),
            )
            self.assertEqual(ComponentState.PRESENT, inspection.state)
            self.assertIsNone(inspection.installed_version)
            self.assertEqual("abc1234", inspection.installed_revision)

            (layout.services / "fixture" / "current.json").write_text(
                json.dumps({"path": str(slot)}),
                encoding="utf-8",
            )
            manual = MarkerComponentDriver().inspect(
                context,
                definition,
                DesiredComponentState(compute=ComputeVariant.CPU),
            )
            self.assertIsNone(manual.installed_version)
            self.assertIsNone(manual.installed_revision)

    def test_registry_rejects_duplicate_ports_paths_and_dependency_cycles(self):
        driver = MarkerComponentDriver()
        one = ComponentDefinition(
            id="one",
            label="One",
            compute_variants=(ComputeVariant.CPU,),
            owned_paths=("services/shared",),
            default_port=8123,
        )
        duplicate = ComponentDefinition(
            id="two",
            label="Two",
            compute_variants=(ComputeVariant.CPU,),
            owned_paths=("services/shared",),
            default_port=8123,
        )
        with self.assertRaisesRegex(ValueError, "share port"):
            ComponentRegistry((one, duplicate), (driver,))
        cyclic_one = one.model_copy(update={"dependencies": ("two",), "default_port": 8123})
        cyclic_two = duplicate.model_copy(
            update={
                "dependencies": ("one",),
                "owned_paths": ("services/two",),
                "default_port": 8124,
            }
        )
        with self.assertRaisesRegex(ValueError, "cycle"):
            ComponentRegistry((cyclic_one, cyclic_two), (driver,))

    def test_plan_links_dependencies_and_rejects_stale_revision(self):
        # Several engines are planned; the disk the tests run on does not matter.
        disk = mock.patch(
            "pandrator_manager.preflight.shutil.disk_usage",
            return_value=mock.Mock(free=10**13),
        )
        disk.start()
        self.addCleanup(disk.stop)
        with tempfile.TemporaryDirectory() as directory:
            # Exercise graph composition independently of the production
            # qualification gate that currently marks fine-tuning remove-only.
            definitions = tuple(
                definition.model_copy(
                    update={
                        "supported_actions": (
                            "install",
                            "update",
                            "repair",
                            "remove",
                        )
                    }
                )
                if definition.id == "xtts_finetuning"
                else definition
                for definition in BUILTIN_COMPONENTS
            )
            application = create_application(
                directory,
                registry=ComponentRegistry(
                    definitions,
                    (MarkerComponentDriver(), AudioCppComponentDriver()),
                ),
            )
            desired = {"xtts_finetuning": DesiredComponentState(compute=ComputeVariant.CPU)}
            plan = application.plan(
                kind=OperationKind.INSTALL,
                desired=desired,
            )
            task_ids = [task.id for task in plan.tasks]
            self.assertEqual(task_ids[0], "operation:preflight")
            self.assertEqual(task_ids[1], "runtime:pixi")
            self.assertIn("xtts:activate", task_ids)
            self.assertTrue(plan.preflight)
            first_trainer = next(task for task in plan.tasks if task.id == "xtts_finetuning:stage")
            self.assertIn("xtts:validate-service", first_trainer.dependencies)
            first_xtts = next(task for task in plan.tasks if task.id == "xtts:stage")
            self.assertIn("operation:preflight", first_xtts.dependencies)
            self.assertIn("runtime:pixi", first_xtts.dependencies)
            self.assertIn("xtts", plan.desired)
            with self.assertRaises(RevisionConflict):
                application.plan(
                    kind=OperationKind.INSTALL,
                    desired=desired,
                    expected_revision=99,
                )

    def test_pandrator_install_plan_starts_application_after_all_tasks(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            plan = application.plan(
                kind=OperationKind.INSTALL,
                desired={"pandrator": DesiredComponentState(options={"start_after_install": True})},
            )

        sentence_model = plan.tasks[-1]
        self.assertEqual("pandrator:sentence-model", sentence_model.id)
        self.assertEqual("download_sentence_model", sentence_model.kind)
        self.assertEqual(("pandrator:start",), sentence_model.dependencies)
        start = next(task for task in plan.tasks if task.id == "pandrator:start")
        self.assertEqual("start_application", start.kind)
        self.assertEqual(
            {
                task.id
                for task in plan.tasks
                if task.id not in {"pandrator:start", "pandrator:sentence-model"}
            },
            set(start.dependencies),
        )

    def test_a_plan_says_what_an_update_of_pandrator_interrupts(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            work = {"label": "Export", "project": "Film", "progress": 0.5, "pauses": False}
            application.planner.running_work = lambda: [work]

            def warnings(component: str) -> str:
                plan = application.plan(
                    kind=OperationKind.INSTALL, desired={component: DesiredComponentState()}
                )
                return " ".join(plan.warnings)

            self.assertIn("Export of “Film” (50 %)", warnings("pandrator"))
            self.assertNotIn("Film", warnings("kokoro"))

    def test_pandrator_is_not_updated_while_a_restored_library_waits(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            waiting = application.context.layout.data / "restore" / "ready.json"
            waiting.parent.mkdir(parents=True)
            waiting.write_text("{}", encoding="utf-8")

            def plan(component: str):
                return application.plan(
                    kind=OperationKind.INSTALL, desired={component: DesiredComponentState()}
                )

            with self.assertRaisesRegex(ManagerError, "Restart Pandrator first, then update it"):
                plan("pandrator")
            self.assertTrue(plan("kokoro").tasks)

    def test_pandrator_start_is_planned_when_only_another_component_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = WorkspaceLayout.from_value(directory)
            layout.ensure_base_directories()
            slot = layout.root / "app" / "versions" / "r1"
            slot.mkdir(parents=True)
            (slot / "marker.txt").write_text("present", encoding="utf-8")
            pointer = layout.root / "app" / "current.json"
            pointer.write_text(
                json.dumps({"path": str(slot), "version": "r1"}),
                encoding="utf-8",
            )
            registry = ComponentRegistry(
                (
                    ComponentDefinition(
                        id="pandrator",
                        label="Pandrator",
                        source_markers=("marker.txt",),
                        compute_variants=(ComputeVariant.CPU,),
                    ),
                    ComponentDefinition(
                        id="other",
                        label="Other",
                        source_markers=("run.py",),
                        owned_paths=("services/other",),
                        repo_url="https://example.invalid/other.git",
                        compute_variants=(ComputeVariant.CPU,),
                    ),
                ),
                (MarkerComponentDriver(),),
            )
            application = create_application(directory, registry=registry)
            plan = application.plan(
                kind=OperationKind.INSTALL,
                desired={
                    "pandrator": DesiredComponentState(
                        compute=ComputeVariant.CPU,
                        options={"start_after_install": True},
                    ),
                    "other": DesiredComponentState(compute=ComputeVariant.CPU),
                },
            )
        self.assertGreater(len(plan.tasks), 1)
        start = plan.tasks[-1]
        self.assertEqual("pandrator:start", start.id)
        self.assertEqual(
            {task.id for task in plan.tasks[:-1]},
            set(start.dependencies),
        )

    def test_private_network_candidates_prefer_active_private_ipv4_interfaces(self):
        addresses = {
            "lo": [mock.Mock(family=socket.AF_INET, address="127.0.0.1")],
            "ethernet": [mock.Mock(family=socket.AF_INET, address="192.168.20.14")],
            "offline": [mock.Mock(family=socket.AF_INET, address="10.10.10.10")],
        }
        stats = {
            "lo": mock.Mock(isup=True),
            "ethernet": mock.Mock(isup=True),
            "offline": mock.Mock(isup=False),
        }
        with (
            mock.patch(
                "pandrator_manager.network.psutil.net_if_addrs",
                return_value=addresses,
            ),
            mock.patch(
                "pandrator_manager.network.psutil.net_if_stats",
                return_value=stats,
            ),
        ):
            candidates = private_network_candidates(8097)

        self.assertEqual(
            (
                {
                    "interface": "ethernet",
                    "address": "192.168.20.14",
                    "url": "http://192.168.20.14:8097",
                },
            ),
            candidates,
        )

    def test_preflight_rejects_missing_configured_ca_bundle(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "missing-ca.pem"
            with mock.patch.dict(
                os.environ,
                {"REQUESTS_CA_BUNDLE": str(missing)},
                clear=False,
            ):
                application = create_application(directory)
            with self.assertRaises(ManagerError) as raised:
                application.plan(
                    kind=OperationKind.INSTALL,
                    desired={"silero": DesiredComponentState()},
                )
            self.assertEqual(raised.exception.code, "preflight_failed")
            checks = (raised.exception.details or {}).get("checks", [])
            self.assertTrue(any(check["code"] == "tls.requests_ca_bundle" for check in checks))

    def test_preflight_rejects_source_install_in_offline_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            with self.assertRaises(ManagerError) as raised:
                application.plan(
                    kind=OperationKind.INSTALL,
                    desired={"silero": DesiredComponentState(options={"offline": True})},
                )
            self.assertEqual(raised.exception.code, "preflight_failed")
            checks = (raised.exception.details or {}).get("checks", [])
            self.assertTrue(any(check["code"] == "offline.silero" for check in checks))

    def test_preflight_rejects_an_explicit_unavailable_compute_variant(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            with (
                mock.patch(
                    "pandrator_manager.preflight.require_compute_available",
                    side_effect=ValueError(
                        "Fish Speech cannot use CUDA: no NVIDIA runtime was detected."
                    ),
                ),
                self.assertRaises(ManagerError) as raised,
            ):
                application.plan(
                    kind=OperationKind.INSTALL,
                    desired={"fish_speech": DesiredComponentState(compute=ComputeVariant.CUDA)},
                )

        self.assertEqual("preflight_failed", raised.exception.code)
        checks = (raised.exception.details or {}).get("checks", [])
        compute = next(check for check in checks if check["code"] == "compute.fish_speech")
        self.assertEqual("error", compute["status"])
        self.assertEqual("cuda", compute["details"]["compute"])

    def test_preflight_reports_occupied_port_without_terminating_listener(self):
        with tempfile.TemporaryDirectory() as directory:
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.addCleanup(listener.close)
            if os.name == "nt":
                listener.setsockopt(
                    socket.SOL_SOCKET,
                    socket.SO_EXCLUSIVEADDRUSE,
                    1,
                )
            listener.bind(("127.0.0.1", 0))
            occupied_port = listener.getsockname()[1]
            definition = ComponentDefinition(
                id="fixture",
                label="Fixture",
                service_key="tts.fixture",
                source_markers=("run.py",),
                owned_paths=("services/fixture",),
                repo_url="https://example.invalid/fixture.git",
                default_port=occupied_port,
            )
            application = create_application(
                directory,
                registry=ComponentRegistry(
                    (definition,),
                    (MarkerComponentDriver(),),
                ),
            )
            plan = application.plan(
                kind=OperationKind.INSTALL,
                desired={"fixture": DesiredComponentState()},
            )
            port_check = next(
                check for check in plan.preflight if check.code == f"port.{occupied_port}"
            )
            self.assertEqual(port_check.status, "warning")
            listener.listen(1)

    def test_list_and_plan_core_do_not_import_qt(self):
        with tempfile.TemporaryDirectory() as directory:
            before = set(sys.modules)
            application = create_application(directory)
            application.list_components()
            application.plan(
                kind=OperationKind.INSTALL,
                desired={"silero": DesiredComponentState()},
                persist=False,
            )
            imported = set(sys.modules).difference(before)
            self.assertFalse(any(name.startswith("PyQt") for name in imported))

    def test_service_update_downloads_before_it_stops_and_validates_last(self):
        with tempfile.TemporaryDirectory() as directory:
            context = ManagerContext(layout=WorkspaceLayout.from_value(directory))
            definition = ComponentDefinition(
                id="fixture",
                label="Fixture",
                service_key="tts.fixture",
                source_markers=("run.py",),
                owned_paths=("services/fixture",),
                repo_url="https://example.invalid/fixture.git",
            )
            tasks = MarkerComponentDriver().plan_update(
                context,
                definition,
                DesiredComponentState(),
                ComponentInspection(
                    component_id="fixture",
                    state=ComponentState.PRESENT,
                ),
            )
            self.assertEqual(
                [task.id.partition(":")[2] for task in tasks],
                ["stage", "verify", "stop", "activate", "validate-service"],
            )
            self.assertIn("fixture:verify", tasks[2].dependencies)
            self.assertIn("fixture:stop", tasks[3].dependencies)
            self.assertIs(tasks[2].inputs["waits_for_work"], True)


class LegacyImporterTests(unittest.TestCase):
    def test_voxcpm_legacy_backend_preserves_explicit_cpu(self):
        self.assertEqual(
            LegacyImporter._compute("voxcpm", {"voxcpm_backend": "cpu"}),
            ComputeVariant.CPU,
        )
        self.assertEqual(
            LegacyImporter._compute("voxcpm", {}),
            ComputeVariant.CUDA,
        )

    def test_crispasr_uses_resolved_legacy_runtime_backend(self):
        self.assertEqual(
            LegacyImporter._compute(
                "crispasr",
                {
                    "crispasr_backend": "auto",
                    "crispasr_runtime_variant": "vulkan",
                },
            ),
            ComputeVariant.VULKAN,
        )
        self.assertEqual(
            LegacyImporter._compute(
                "crispasr",
                {
                    "crispasr_backend": "cuda",
                    "crispasr_runtime_variant": "unknown",
                },
            ),
            ComputeVariant.CUDA,
        )
        self.assertEqual(
            LegacyImporter._compute(
                "crispasr",
                {"crispasr_backend": "auto"},
            ),
            ComputeVariant.CPU,
        )

    def test_legacy_inspection_is_read_only_and_maps_fish_cpu_as_one_component(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = WorkspaceLayout.from_value(directory)
            layout.root.mkdir()
            fish = layout.root / "fishs2-cpp-fastapi"
            fish.mkdir()
            (fish / "run.py").write_text("", encoding="utf-8")
            (fish / "pyproject.toml").write_text("", encoding="utf-8")
            (layout.root / "config.json").write_text(
                json.dumps(
                    {
                        "fishs2_support": True,
                        "fishs2_gpu_support": False,
                        "fishs2_backend": "auto",
                        "fishs2_model_quant": "q6_k",
                    }
                ),
                encoding="utf-8",
            )
            layout.ensure_base_directories()
            store = ManagerStore(layout.database)
            context = ManagerContext(layout=layout)
            importer = LegacyImporter(context, store, builtin_registry())

            report = importer.inspect()
            assert report is not None

            self.assertTrue(report.valid)
            self.assertEqual(
                report.desired["fish_speech"].compute,
                ComputeVariant.CPU,
            )
            self.assertEqual(
                report.inspections["fish_speech"].state,
                ComponentState.PRESENT,
            )
            self.assertFalse((layout.state / "legacy").exists())
            revision, _ = importer.apply_with_result(report, confirmed=True)
            self.assertEqual(revision, 1)
            self.assertTrue((layout.state / "legacy").is_dir())
            self.assertTrue(fish.is_dir())

    def test_sentence_model_files_must_come_from_one_snapshot(self):
        from pandrator_manager.components.builtin import SENTENCE_MODEL_FILES

        with tempfile.TemporaryDirectory() as directory:
            layout = WorkspaceLayout.from_value(directory)
            context = ManagerContext(layout=layout, environment={})
            hub = layout.cache / "huggingface" / "hub"
            pinned = {
                (repository, filename): revision
                for repository, filename, revision, _size in SENTENCE_MODEL_FILES
            }
            folders = {}
            for (repository, filename), revision in pinned.items():
                folder = hub / ("models--" + repository.replace("/", "--")) / "snapshots" / revision
                folder.mkdir(parents=True, exist_ok=True)
                (folder / filename).write_bytes(b"model")
                folders[(repository, filename)] = folder

            self.assertTrue(sentence_model_cached(context))

            config_folder = folders[
                (
                    "segment-any-text/sat-12l-sm",
                    "config.json",
                )
            ]
            (config_folder / "config.json").unlink()
            unrelated = config_folder.parent / "other-revision"
            unrelated.mkdir()
            (unrelated / "config.json").write_bytes(b"model")
            self.assertFalse(sentence_model_cached(context))

            (config_folder / "config.json").write_bytes(b"model")
            self.assertTrue(sentence_model_cached(context))

            older = config_folder.parent / ("b" * 40)
            older.mkdir()
            for filename in ("model_optimized.onnx", "config.json"):
                (older / filename).write_bytes(b"old model")
            pinned_model = folders[
                (
                    "segment-any-text/sat-12l-sm",
                    "model_optimized.onnx",
                )
            ]
            (pinned_model / "model_optimized.onnx").unlink()
            self.assertTrue(sentence_model_cached(context))

    def test_known_legacy_data_directories_are_not_reported_as_unknown(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = WorkspaceLayout.from_value(directory)
            layout.root.mkdir()
            (layout.root / "config.json").write_text("{}", encoding="utf-8")
            for name in (
                "sessions",
                "artifacts",
                "uploads",
                "rvc_models",
            ):
                (layout.root / name).mkdir()
            (layout.root / "migration-web-v1.json").write_text(
                '{"status":"complete"}',
                encoding="utf-8",
            )
            (layout.root / ".flask-secret").write_text(
                "legacy-secret",
                encoding="utf-8",
            )
            layout.ensure_base_directories()
            importer = LegacyImporter(
                ManagerContext(layout=layout),
                ManagerStore(layout.database),
                builtin_registry(),
            )

            report = importer.inspect()
            assert report is not None

            self.assertIsNotNone(report)
            self.assertNotIn("sessions", report.unknown_paths)
            self.assertNotIn("artifacts", report.unknown_paths)
            self.assertNotIn("uploads", report.unknown_paths)
            self.assertNotIn("rvc_models", report.unknown_paths)
            self.assertNotIn(
                "migration-web-v1.json",
                report.unknown_paths,
            )
            self.assertNotIn(".flask-secret", report.unknown_paths)

    def test_legacy_data_reconciliation_is_additive_conflict_safe_and_reversible(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = WorkspaceLayout.from_value(directory)
            layout.ensure_base_directories()
            legacy_app = layout.root / "Pandrator"
            output = legacy_app / "Outputs" / "Book"
            output.mkdir(parents=True)
            (output / "chapter.wav").write_bytes(b"audio")
            (layout.root / "config.json").write_text(
                '{"legacy": true}',
                encoding="utf-8",
            )
            (layout.data / "config.json").write_text(
                '{"current": true}',
                encoding="utf-8",
            )

            inventory = legacy_data_inventory(layout)
            result = reconcile_legacy_data(
                layout,
                inventory=inventory,
            )

            self.assertEqual(
                (layout.data / "Outputs" / "Book" / "chapter.wav").read_bytes(),
                b"audio",
            )
            self.assertTrue((output / "chapter.wav").is_file())
            conflict = layout.data / "legacy-conflicts" / "workspace" / "config.json"
            self.assertEqual(conflict.read_text(encoding="utf-8"), '{"legacy": true}')
            self.assertEqual(len(result["conflicts"]), 1)

            rollback_legacy_data(layout, result)
            self.assertFalse((layout.data / "Outputs" / "Book" / "chapter.wav").exists())
            self.assertFalse(conflict.exists())
            self.assertEqual(
                (layout.data / "config.json").read_text(encoding="utf-8"),
                '{"current": true}',
            )
            self.assertTrue((output / "chapter.wav").is_file())

    def test_legacy_inventory_revision_detects_changes_after_plan_review(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = WorkspaceLayout.from_value(directory)
            layout.ensure_base_directories()
            output = layout.root / "Outputs" / "chapter.wav"
            output.parent.mkdir()
            output.write_bytes(b"first")

            first = legacy_data_inventory(layout)
            output.write_bytes(b"changed content")
            second = legacy_data_inventory(layout)

            self.assertNotEqual(
                first.revision_digest,
                second.revision_digest,
            )
            self.assertNotEqual(
                first.as_dict(),
                second.as_dict(),
            )

    def test_legacy_import_discovers_disabled_components_and_validated_shared_paths(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            layout = WorkspaceLayout.from_value(directory)
            layout.root.mkdir()
            fish = layout.root / "fishs2-cpp-fastapi"
            fish.mkdir()
            (fish / "run.py").write_text("", encoding="utf-8")
            (fish / "pyproject.toml").write_text("", encoding="utf-8")
            pixi = layout.root / ".pixi-home" / "bin"
            pixi.mkdir(parents=True)
            (pixi / ("pixi.exe" if os.name == "nt" else "pixi")).write_bytes(b"pixi")
            (layout.root / ".pixi-cache").mkdir()
            (layout.root / "config.json").write_text(
                json.dumps({"fishs2_support": False}),
                encoding="utf-8",
            )
            packaging = layout.root / "packaging_layout.json"
            packaging.write_text(
                json.dumps(
                    {
                        "layout_version": 1,
                        "shared_paths": [
                            ".pixi-home",
                            ".pixi-cache",
                            "../outside",
                        ],
                        "component_paths": {
                            "fishs2": ["fishs2-cpp-fastapi"],
                        },
                    }
                ),
                encoding="utf-8",
            )
            layout.ensure_base_directories()
            store = ManagerStore(layout.database)
            importer = LegacyImporter(
                ManagerContext(layout=layout),
                store,
                builtin_registry(),
            )

            report = importer.inspect()
            assert report is not None

            self.assertIn("fish_speech", report.positively_identified)
            self.assertIn("fish_speech", report.desired)
            self.assertTrue(any("disabled" in warning for warning in report.warnings))
            owned = {Path(item.path).name for item in report.ownership}
            self.assertIn("fishs2-cpp-fastapi", owned)
            self.assertIn(".pixi-home", owned)
            self.assertIn(".pixi-cache", owned)
            self.assertNotIn("outside", owned)

            reviewed_digest = report.source_digest
            packaging.write_text(
                packaging.read_text(encoding="utf-8") + " ",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "changed"):
                importer.apply_with_result(report, confirmed=True)
            changed_report = importer.inspect()
            assert changed_report is not None
            self.assertNotEqual(
                reviewed_digest,
                changed_report.source_digest,
            )

            current = importer.inspect()
            assert current is not None
            importer.apply_with_result(current, confirmed=True)
            records = {Path(record["path"]).name: record for record in store.owned_paths()}
            self.assertEqual(
                records["fishs2-cpp-fastapi"]["owner_id"],
                "fish_speech",
            )
            self.assertEqual(
                records[".pixi-home"]["owner_kind"],
                "legacy_shared",
            )

    def test_application_import_requires_reviewed_digest_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            layout = application.context.layout
            (layout.root / "config.json").write_text(
                json.dumps({"silero_support": False}),
                encoding="utf-8",
            )
            legacy_database = layout.root / "pandrator.sqlite3"
            with closing(sqlite3.connect(legacy_database)) as database:
                database.execute("CREATE TABLE fixture(value TEXT NOT NULL)")
                database.execute("INSERT INTO fixture VALUES ('legacy')")
                database.commit()
            (layout.root / "migration-web-v1.json").write_text(
                '{"version":1,"status":"complete"}',
                encoding="utf-8",
            )
            (layout.root / ".flask-secret").write_text(
                "existing-cookie-secret",
                encoding="utf-8",
            )
            report = application.legacy_report()
            assert report is not None
            self.assertIsNotNone(report)
            self.assertTrue(report.valid)

            imported = application.import_legacy(
                source_digest=report.source_digest,
                confirmed=True,
            )
            replay = application.import_legacy(
                source_digest=report.source_digest,
                confirmed=True,
            )

            self.assertEqual(imported["status"], "imported")
            self.assertEqual(replay["status"], "already_imported")
            self.assertEqual(
                imported["configuration_revision"],
                replay["configuration_revision"],
            )
            with closing(sqlite3.connect(layout.data / "pandrator.sqlite3")) as database:
                self.assertEqual(
                    database.execute("SELECT value FROM fixture").fetchone(),
                    ("legacy",),
                )
            self.assertIn(
                str(layout.data / "pandrator.sqlite3"),
                imported["data_reconciliation"]["created"],
            )
            self.assertEqual(
                (layout.data / "migration-web-v1.json").read_text(encoding="utf-8"),
                '{"version":1,"status":"complete"}',
            )
            self.assertEqual(
                (layout.data / ".flask-secret").read_text(encoding="utf-8"),
                "existing-cookie-secret",
            )
            self.assertEqual(
                imported["data_reconciliation"],
                replay["data_reconciliation"],
            )

    def test_legacy_import_reports_conflicts_and_refuses_a_held_lifecycle_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            layout = application.context.layout
            (layout.root / "config.json").write_text(
                '{"silero_support": false}',
                encoding="utf-8",
            )
            legacy_database = layout.root / "pandrator.sqlite3"
            with closing(sqlite3.connect(legacy_database)) as database:
                database.execute("CREATE TABLE fixture(value TEXT NOT NULL)")
                database.execute("INSERT INTO fixture VALUES ('old')")
                database.commit()
            (layout.root / "migration-web-v1.json").write_text(
                '{"version":1,"status":"complete"}',
                encoding="utf-8",
            )
            layout.data.mkdir(parents=True, exist_ok=True)
            (layout.data / "pandrator.sqlite3").write_bytes(b"new database")
            report = application.legacy_report()
            assert report is not None
            holding = threading.Event()
            release = threading.Event()

            # The lock is held by another thread; the import refuses at once.
            def hold_only():
                with application.lifecycle_lock:
                    holding.set()
                    release.wait(120)

            holder = threading.Thread(target=hold_only)
            holder.start()
            self.assertTrue(holding.wait(10))
            try:
                with self.assertRaises(ManagerError) as raised:
                    application.import_legacy(
                        source_digest=report.source_digest,
                        confirmed=True,
                    )
            finally:
                release.set()
                holder.join(30)
            self.assertEqual(raised.exception.code, "maintenance_in_progress")
            self.assertEqual(raised.exception.http_status, 409)
            imported = application.import_legacy(
                source_digest=report.source_digest,
                confirmed=True,
            )
            self.assertEqual(len(imported["conflicts"]), 1)
            self.assertEqual(
                imported["conflicts"][0]["source"],
                str(legacy_database),
            )
            self.assertIn(
                "legacy-conflicts",
                imported["conflicts"][0]["preserved_as"],
            )

    def test_malformed_legacy_config_is_quarantined_only_after_confirmation(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            source = application.context.layout.root / "config.json"
            source.write_text("{broken", encoding="utf-8")
            importer = LegacyImporter(
                application.context,
                application.store,
                application.registry,
            )
            report = importer.inspect()
            assert report is not None
            self.assertFalse(report.valid)
            self.assertFalse((application.context.layout.state / "quarantine").exists())
            with self.assertRaisesRegex(ValueError, "confirmation"):
                importer.apply_with_result(report, confirmed=False)
            importer.apply_with_result(report, confirmed=True)
            self.assertTrue((application.context.layout.state / "quarantine").is_dir())
            self.assertEqual(source.read_text(encoding="utf-8"), "{broken")


class CoreAdapterTests(unittest.TestCase):
    def test_rvc_runtime_uses_platform_script_and_passes_shared_pixi_path(self):
        with tempfile.TemporaryDirectory(prefix="with space ") as directory:
            layout = WorkspaceLayout.from_value(directory)
            layout.ensure_base_directories()
            versions = layout.services / "rvc" / "versions"
            slot = versions / "fixture"
            slot.mkdir(parents=True)
            script = slot / ("run.bat" if os.name == "nt" else "run.sh")
            script.write_text("echo started", encoding="utf-8")
            (layout.services / "rvc" / "current.json").write_text(
                json.dumps({"path": str(slot)}),
                encoding="utf-8",
            )
            spec = component_runtime_spec(
                layout,
                "rvc",
                ResolvedComponentState(
                    compute=ComputeVariant.CPU,
                    platform="test",
                ),
            )
            self.assertIsNotNone(spec)
            assert spec is not None
            started = subprocess.run(
                [spec.executable, *spec.arguments],
                cwd=spec.cwd,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(started.returncode, 0, started.stderr)
            self.assertIn("started", started.stdout)
            self.assertIn("--pixi-path", spec.arguments)
            self.assertIn(str(pixi_executable(layout)), spec.arguments)

    def test_artifact_spec_and_extractor_reject_unsafe_inputs(self):
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            ArtifactSpec(url="http://example.test/file", sha256="0" * 64)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "unsafe.zip"
            with zipfile.ZipFile(archive, "w") as handle:
                handle.writestr("../outside.txt", "unsafe")
            with self.assertRaisesRegex(ValueError, "unsafe path"):
                SafeExtractor().extract(archive, root / "output")
            self.assertFalse((root / "outside.txt").exists())

    def test_verified_download_cache_supports_offline_reuse(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "artifact.bin"
            target.write_bytes(b"cached release")
            spec = ArtifactSpec(
                url="https://example.invalid/artifact.bin",
                sha256=hashlib.sha256(b"cached release").hexdigest(),
                size_bytes=len(b"cached release"),
            )
            selected = ArtifactDownloader().download(
                spec,
                target,
                offline=True,
            )
            self.assertEqual(selected, target.resolve())
            target.write_bytes(b"tampered")
            with self.assertRaisesRegex(FileNotFoundError, "cache"):
                ArtifactDownloader().download(
                    spec,
                    target,
                    offline=True,
                )

    def test_artifact_downloader_uses_custom_ca_and_rejects_http_redirect(self):
        with tempfile.TemporaryDirectory() as directory:
            ca_bundle = Path(directory) / "company.pem"
            ca_bundle.write_bytes(Path(certifi.where()).read_bytes())
            session = mock.Mock()
            redirect = mock.Mock(
                status_code=302,
                headers={"Location": "http://example.invalid/artifact.bin"},
            )
            session.get.return_value = redirect
            downloader = ArtifactDownloader(
                session=session,
                environment={"PANDRATOR_CA_BUNDLE": str(ca_bundle)},
            )

            with self.assertRaisesRegex(ValueError, "left HTTPS"):
                downloader._open_https("https://example.invalid/artifact.bin")

            redirect.close.assert_called_once_with()
            session.get.assert_called_once_with(
                "https://example.invalid/artifact.bin",
                stream=True,
                timeout=(30, 30),
                allow_redirects=False,
                verify=str(ca_bundle.resolve()),
            )

    def test_command_runner_bounds_output_and_reaps_timed_out_tree(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "child.pid"
            code = (
                "import subprocess,sys,time,pathlib;"
                "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);"
                f"pathlib.Path({str(marker)!r}).write_text(str(child.pid));"
                "time.sleep(60)"
            )
            runner = CommandRunner()
            with self.assertRaises(subprocess.TimeoutExpired):
                runner.run(
                    CommandSpec(
                        argv=(sys.executable, "-c", code),
                        timeout_seconds=1.5,
                        label="timeout-test",
                    )
                )
            child_pid = int(marker.read_text(encoding="utf-8"))
            deadline = time.monotonic() + 5
            while psutil.pid_exists(child_pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse(psutil.pid_exists(child_pid))

            result = runner.run(
                CommandSpec(
                    argv=(sys.executable, "-c", "print('x' * 10000)"),
                    output_limit_bytes=1024,
                )
            )
            self.assertTrue(result.output_truncated)
            self.assertLessEqual(len(result.stdout.encode("utf-8")), 1024)

    def test_timeout_streams_preserve_captured_bytes_and_stdout_alias(self):
        payloads = (
            ("streams", "Łódź 你好\n".encode("utf-8") + b"bad:\xff\n", b"stderr:\xfe\n"),
            ("empty", b"", b""),
        )
        with tempfile.TemporaryDirectory() as directory:
            for label, stdout, stderr in payloads:
                with self.subTest(label=label):
                    marker = Path(directory) / f"{label}.pid"
                    write_streams = f"os.write(1,{stdout!r});os.write(2,{stderr!r});"
                    code = (
                        "import os,time,pathlib;"
                        f"pathlib.Path({str(marker)!r}).write_text(str(os.getpid()));"
                        + write_streams
                        + "time.sleep(60)"
                    )
                    runner = CommandRunner()
                    with self.assertRaises(subprocess.TimeoutExpired) as raised:
                        runner.run(
                            CommandSpec(
                                argv=(sys.executable, "-c", code),
                                timeout_seconds=1.0,
                                label=f"timeout-{label}",
                            )
                        )
                    error = raised.exception
                    assert isinstance(error.output, bytes)
                    assert isinstance(error.stderr, bytes)
                    self.assertEqual(error.output, stdout)
                    self.assertEqual(error.stderr, stderr)
                    self.assertIs(error.stdout, error.output)
                    self.assertFalse(psutil.pid_exists(int(marker.read_text())))

                    result = runner.run(
                        CommandSpec(
                            argv=(sys.executable, "-c", "import os;" + write_streams),
                        )
                    )
                    self.assertEqual(result.stdout, stdout.decode("utf-8", errors="replace"))
                    self.assertEqual(result.stderr, stderr.decode("utf-8", errors="replace"))

    def test_cancelled_command_never_starts(self):
        cancellation = CancellationToken()
        cancellation.request()
        with self.assertRaises(CancellationRequested):
            CommandRunner(cancellation=cancellation).run(
                CommandSpec(argv=(sys.executable, "-c", "pass"))
            )

    def test_pixi_bootstrap_selects_qualified_platform_assets(self):
        windows_asset = pixi_asset_for("Windows", "AMD64")
        linux_x64_asset = pixi_asset_for("Linux", "x86_64")
        linux_arm64_asset = pixi_asset_for("Linux", "arm64")
        self.assertEqual(PIXI_VERSION, "0.87.0")
        self.assertEqual(
            (windows_asset.url, windows_asset.sha256, windows_asset.member),
            (
                "https://github.com/prefix-dev/pixi/releases/download/v0.87.0/pixi-x86_64-pc-windows-msvc.zip",
                "1228849939ff63824c5747942f3b18afa6d8daca3803eab22e34f7e9a0587420",
                "pixi.exe",
            ),
        )
        self.assertEqual(
            (linux_x64_asset.url, linux_x64_asset.sha256, linux_x64_asset.member),
            (
                "https://github.com/prefix-dev/pixi/releases/download/v0.87.0/pixi-x86_64-unknown-linux-musl.tar.gz",
                "8b101f60fcd7a3792e5788f92477f9e5d77ab7aa57f30ab25e244fbf7bac6aa7",
                "pixi",
            ),
        )
        self.assertEqual(
            (
                linux_arm64_asset.url,
                linux_arm64_asset.sha256,
                linux_arm64_asset.member,
            ),
            (
                "https://github.com/prefix-dev/pixi/releases/download/v0.87.0/pixi-aarch64-unknown-linux-musl.tar.gz",
                "d30d089b12d00802d01cb5c87a5a74b2259feee045b4fef75956249910c08f34",
                "pixi",
            ),
        )
        self.assertEqual(
            windows_asset.member,
            "pixi.exe",
        )
        self.assertEqual(
            linux_arm64_asset.architecture,
            "aarch64",
        )
        with self.assertRaises(ManagerError) as raised:
            pixi_asset_for("Darwin", "arm64")
        self.assertEqual(
            raised.exception.code,
            "unsupported_runtime_tool_platform",
        )

    def test_pixi_bootstrap_promotes_cached_verified_archive_and_rolls_back(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = WorkspaceLayout.from_value(directory)
            layout.ensure_base_directories()
            archive = Path(directory) / "pixi-fixture.zip"
            with zipfile.ZipFile(archive, "w") as handle:
                handle.writestr("pixi.exe", b"fixture-pixi")
            payload = archive.read_bytes()
            asset = PixiAsset(
                system="windows",
                architecture="x86_64",
                url="https://example.invalid/pixi-fixture.zip",
                sha256=hashlib.sha256(payload).hexdigest(),
                member="pixi.exe",
            )
            cache = layout.cache / "artifacts" / f"pixi-{PIXI_VERSION}" / asset.filename
            cache.parent.mkdir(parents=True)
            cache.write_bytes(payload)
            runner = mock.Mock()
            runner.run.return_value = mock.Mock(
                stdout=f"pixi {PIXI_VERSION}",
                stderr="",
            )
            bootstrapper = PixiBootstrapper(
                ManagerContext(
                    layout=layout,
                    system="Windows",
                    architecture="AMD64",
                    environment={},
                ),
                runner=runner,
                asset=asset,
            )
            operation_staging = layout.staging / "operation"
            operation_backup = layout.backups / "operation"

            result = bootstrapper.ensure(
                operation_staging,
                operation_backup,
                offline=True,
            )

            self.assertTrue(result["changed"])
            self.assertEqual(result["version"], PIXI_VERSION)
            self.assertEqual(
                bootstrapper.target.read_bytes(),
                b"fixture-pixi",
            )
            self.assertEqual(
                result["ownership"]["owner_kind"],
                "runtime_tool",
            )
            bootstrapper.rollback(operation_staging)
            self.assertFalse(bootstrapper.target.exists())

    def test_a_new_pixi_leaves_the_one_an_older_pandrator_asks_for(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = WorkspaceLayout.from_value(directory)
            layout.ensure_base_directories()
            suffix = ".exe" if os.name == "nt" else ""
            before = layout.bin / f"pixi{suffix}"
            current = layout.bin / f"pixi-{PIXI_VERSION}{suffix}"
            manifests = {}
            for name, line in {
                "0.21.2": 'requires-pixi = "==0.83.0"',
                "0.21.3": 'requires-pixi = ">=0.83.0"',
                "none": "",
                "unreadable": 'requires-pixi = "0.83.*',
            }.items():
                manifests[name] = Path(directory) / f"{name}.toml"
                manifests[name].write_text(f"[workspace]\n{line}\n", encoding="utf-8")

            # A Manager that was only updated: the old Pixi is all there is.
            before.write_bytes(b"0.83.0")
            for manifest in (None, *manifests.values()):
                self.assertEqual(pixi_executable(layout, manifest), before)

            # After the next installation both are there.
            current.write_bytes(b"new")
            self.assertEqual(pixi_executable(layout), current)
            self.assertEqual(pixi_executable(layout, manifests["0.21.2"]), before)
            for name in ("0.21.3", "none", "unreadable"):
                self.assertEqual(pixi_executable(layout, manifests[name]), current)

            # A new installation never had the old one.
            before.unlink()
            for manifest in (None, *manifests.values()):
                self.assertEqual(pixi_executable(layout, manifest), current)

    def test_pixi_bootstrap_requires_ownership_to_replace_and_restores_previous(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = WorkspaceLayout.from_value(directory)
            layout.ensure_base_directories()
            archive = Path(directory) / "pixi-fixture.zip"
            with zipfile.ZipFile(archive, "w") as handle:
                handle.writestr("pixi.exe", b"new-pixi")
            payload = archive.read_bytes()
            asset = PixiAsset(
                system="windows",
                architecture="x86_64",
                url="https://example.invalid/pixi-fixture.zip",
                sha256=hashlib.sha256(payload).hexdigest(),
                member="pixi.exe",
            )
            cache = layout.cache / "artifacts" / f"pixi-{PIXI_VERSION}" / asset.filename
            cache.parent.mkdir(parents=True)
            cache.write_bytes(payload)
            context = ManagerContext(
                layout=layout,
                system="Windows",
                architecture="AMD64",
                environment={},
            )
            runner = mock.Mock()
            runner.run.return_value = mock.Mock(
                stdout="pixi 0.1.0",
                stderr="",
            )
            bootstrapper = PixiBootstrapper(
                context,
                runner=runner,
                asset=asset,
            )
            bootstrapper.target.write_bytes(b"old-pixi")
            operation_staging = layout.staging / "operation"
            operation_backup = layout.backups / "operation"
            with self.assertRaises(ManagerError) as raised:
                bootstrapper.ensure(
                    operation_staging,
                    operation_backup,
                    offline=True,
                )
            self.assertEqual(raised.exception.code, "runtime_tool_conflict")
            self.assertEqual(bootstrapper.target.read_bytes(), b"old-pixi")

            runner.run.side_effect = [
                mock.Mock(stdout="pixi 0.1.0", stderr=""),
                mock.Mock(stdout=f"pixi {PIXI_VERSION}", stderr=""),
            ]
            result = bootstrapper.ensure(
                operation_staging,
                operation_backup,
                replace_existing=True,
                offline=True,
            )
            self.assertTrue(result["changed"])
            self.assertEqual(bootstrapper.target.read_bytes(), b"new-pixi")
            bootstrapper.rollback(operation_staging)
            self.assertEqual(bootstrapper.target.read_bytes(), b"old-pixi")


class NewerManagerStateTests(unittest.TestCase):
    def test_a_state_database_from_a_newer_manager_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "manager.sqlite3"
            ManagerStore(database)
            with closing(sqlite3.connect(database)) as connection:
                connection.execute(
                    "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (999, 0.0),
                )
                connection.commit()
            with self.assertRaises(RuntimeError) as raised:
                ManagerStore(database)
            self.assertIn("made by a newer Manager", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
