import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from unittest import mock

import pandrator_manager.control_files as control_files_module
import pandrator_manager.legacy_data as legacy_data_module
import pandrator_manager.lifecycle as lifecycle_module
import pandrator_manager.operations.uninstall_tasks as uninstall_tasks_module
import pandrator_manager.uninstall as uninstall_module
from pandrator_manager import tray_autostart as tray_autostart_module
from pandrator_manager.api import create_api
from pandrator_manager.application import create_application
from pandrator_manager.client import ManagerClient, ProductUninstalled
from pandrator_manager.context import WorkspaceLayout
from pandrator_manager.desktop import HOST_TEMP_MARKER
from pandrator_manager.environments.temporary import platform_temp_variables
from pandrator_manager.errors import ManagerError
from pandrator_manager.file_lock import FileLock
from pandrator_manager.launcher import install_stable_launcher
from pandrator_manager.legacy_data import (
    legacy_data_inventory,
    legacy_item_copied,
    reconcile_legacy_data,
)
from pandrator_manager.models import (
    DesiredComponentState,
    HealthResult,
    HealthState,
    ManagedService,
    OperationKind,
    OperationState,
    TaskState,
)
from pandrator_manager.operations import OperationEngine
from pandrator_manager.operations.contracts import OperationTaskContext
from pandrator_manager.operations.handlers import FilesystemTaskHandler
from pandrator_manager.state import ManagerStore
from pandrator_manager.supervisor import ProcessSupervisor
from pandrator_manager.uninstall import (
    UninstallHandoffPayload,
    clear_uninstall_status,
    pending_uninstalls,
    read_uninstall_handoff,
    read_uninstall_status,
)


class _UninstallSupervisor(ProcessSupervisor):
    def __init__(self, store: ManagerStore) -> None:
        self.store = store
        self.services = {
            "fixture.service": ManagedService(
                id="fixture.service",
                component_id="silero",
                service_key="fixture.service",
                desired_running=True,
                health=HealthResult(
                    state=HealthState.STOPPED,
                    service_id="fixture.service",
                ),
            )
        }
        self.store.save_service(self.services["fixture.service"])
        self.started: list[str] = []

    def runs_or_comes_back(self, service_ids) -> bool:
        return False

    def snapshot(self, *, wait_seconds: float = -1) -> list[ManagedService]:
        return [service.model_copy(deep=True) for service in self.services.values()]

    def stop_all(self) -> list[ManagedService]:
        stopped = []
        for service in self.services.values():
            if service.desired_running or service.process is not None:
                service.desired_running = False
                service.process = None
                service.health = HealthResult(
                    state=HealthState.STOPPED,
                    service_id=service.id,
                )
                self.store.save_service(service)
                stopped.append(service.model_copy(deep=True))
        return stopped

    def start(self, service_id: str, **_options) -> ManagedService:
        service = self.services[service_id]
        service.desired_running = True
        service.health = HealthResult(
            state=HealthState.HEALTHY,
            service_id=service_id,
        )
        self.store.save_service(service)
        self.started.append(service_id)
        return service.model_copy(deep=True)


class ManagerUninstallTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temporary.cleanup)
        self.environment_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(Path(self.temporary.name) / "home"),
                "APPDATA": str(Path(self.temporary.name) / "appdata"),
                "XDG_CONFIG_HOME": str(Path(self.temporary.name) / "xdg-config"),
                "XDG_DATA_HOME": str(Path(self.temporary.name) / "xdg-data"),
            },
        )
        self.environment_patch.start()
        self.addCleanup(self.environment_patch.stop)
        self.application = create_application(self.temporary.name)
        self.layout = self.application.context.layout
        self.supervisor = _UninstallSupervisor(self.application.store)
        (self.layout.root / "app").mkdir(parents=True, exist_ok=True)
        (self.layout.root / "app" / "software.txt").write_text(
            "owned",
            encoding="utf-8",
        )
        (self.layout.data / "user.txt").write_text(
            "preserve me",
            encoding="utf-8",
        )
        self.tray_configurator = self._linux_tray_autostart_configurator()
        self.tray_autostart_patch = mock.patch.object(
            uninstall_module,
            "configure_tray_autostart",
            new=self.tray_configurator,
        )
        self.tray_autostart_patch.start()
        self.addCleanup(self.tray_autostart_patch.stop)

    @staticmethod
    def _linux_tray_autostart_configurator() -> Callable[..., Path | str]:
        configure = uninstall_module.configure_tray_autostart

        def isolated_configure(
            layout: WorkspaceLayout,
            *,
            enabled: bool,
        ) -> Path | str:
            with (
                mock.patch.object(tray_autostart_module.sys, "platform", "linux"),
                mock.patch.object(
                    tray_autostart_module,
                    "_tray_command",
                    return_value=("python", "-m", "pandrator_manager.tray"),
                ),
            ):
                return configure(layout, enabled=enabled)

        return isolated_configure

    def _plan(
        self,
        *,
        purge_data=False,
        export_data=None,
    ):
        return self.application.uninstall_plan(
            purge_data=purge_data,
            export_data=export_data,
        )

    def _pending_operation(self, plan):
        operation, created = self.application.submit_operation(
            plan_id=plan.id,
            plan_digest=plan.digest,
            accepted_confirmations=tuple(confirmation.key for confirmation in plan.confirmations),
            idempotency_key=f"uninstall-{plan.id}",
        )
        self.assertTrue(created)
        engine = OperationEngine(
            self.application.context,
            self.application.store,
            self.application.registry,
            supervisor=self.supervisor,
            manager_handoff_callback=lambda _execution, _result: None,
        )
        engine._execute(operation.id)
        pending = self.application.store.get_operation(operation.id)
        self.assertEqual(pending.state, OperationState.HANDOFF_PENDING)
        return operation

    @unittest.skipIf(os.name == "nt", "needs a small program that can be copied")
    def test_a_program_started_by_hand_from_the_installation_stops_the_removal(self):
        program = self.layout.root / "app" / "versions" / "one" / "waits"
        program.parent.mkdir(parents=True)
        # Not a copy of "sleep": some systems keep all such commands in one program.
        shutil.copy(shutil.which("sh"), program)
        # A Python environment often has only a link to the program.
        python = self.layout.root / "envs" / "one" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.symlink_to(sys.executable)
        by_hand = [
            subprocess.Popen(command, stdin=subprocess.PIPE)
            for command in (
                [str(program), "-c", "read line"],
                [str(python), "-c", "input()"],
            )
        ]

        def close() -> None:
            for process in by_hand:
                process.communicate()

        self.addCleanup(close)
        plan = self._plan()
        operation, _created = self.application.submit_operation(
            plan_id=plan.id,
            plan_digest=plan.digest,
            accepted_confirmations=tuple(item.key for item in plan.confirmations),
            idempotency_key=f"uninstall-{plan.id}",
        )
        engine = OperationEngine(
            self.application.context,
            self.application.store,
            self.application.registry,
            supervisor=self.supervisor,
            manager_handoff_callback=lambda _execution, _result: None,
        )
        engine._execute(operation.id)

        ended = self.application.store.get_operation(operation.id)
        self.assertNotEqual(ended.state, OperationState.HANDOFF_PENDING)
        self.assertIn(f"waits (process {by_hand[0].pid})", str(ended.error_message))
        self.assertIn(f"(process {by_hand[1].pid})", str(ended.error_message))
        self.assertTrue(self.supervisor.services["fixture.service"].desired_running)
        self.assertTrue(program.is_file())

        close()
        self._pending_operation(self._plan())

    def test_the_helper_does_not_work_in_a_folder_it_moves_away(self):
        # A packaged helper is unpacked in its temporary folder. In that of the
        # Manager, inside "state", Windows refuses to move "state" away.
        operation = self._pending_operation(self._plan())
        own = self.layout.state / "temp" / "process-manager"
        variables = platform_temp_variables()
        environment = {
            **dict.fromkeys(variables, str(own)),
            HOST_TEMP_MARKER: json.dumps(dict.fromkeys(variables, "/persons/own")),
        }
        process = mock.Mock(pid=4)
        process.poll.return_value = None
        with (
            mock.patch.dict(os.environ, environment),
            mock.patch.object(sys, "frozen", True, create=True),
            mock.patch.object(subprocess, "Popen", return_value=process) as start,
        ):
            uninstall_module.UninstallHandoffCoordinator(
                self.layout, shutdown_callback=mock.Mock()
            )(
                None,
                {
                    "handoff_descriptor": str(
                        uninstall_module.uninstall_control_root(self.layout)
                        / f"{operation.id}.pending.json"
                    )
                },
            )
            ManagerClient.start_daemon(self.layout.workspace)
        self.assertEqual(2, start.call_count)
        for call in start.call_args_list:
            for variable in variables:
                self.assertEqual("/persons/own", call.kwargs["env"][variable])

    def test_uninstall_task_overrides_and_fresh_handoff_bindings_survive_rollback(self):
        inspected: list[Path] = []

        class ObservingHandler(FilesystemTaskHandler):
            @staticmethod
            def _link_like(path: Path) -> bool:
                inspected.append(path)
                return FilesystemTaskHandler._link_like(path)

        handler = ObservingHandler()
        native_prepare = uninstall_module.prepare_uninstall_handoff
        native_rollback = uninstall_module.rollback_prepared_uninstall
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                destination = Path(self.temporary.name) / f"export-{attempt}.zip"
                plan = self._plan(export_data=str(destination))
                operation, created = self.application.submit_operation(
                    plan_id=plan.id,
                    plan_digest=plan.digest,
                    accepted_confirmations=tuple(
                        confirmation.key for confirmation in plan.confirmations
                    ),
                    idempotency_key=f"uninstall-{plan.id}",
                )
                self.assertTrue(created)

                def reject_after_preparation(**kwargs):
                    result = native_prepare(**kwargs)
                    operation_id = kwargs["operation_id"]
                    envelope, _ = read_uninstall_handoff(self.layout, operation_id)
                    self.assertEqual(envelope.payload.operation_id, operation_id)
                    self.assertTrue(Path(result["handoff_descriptor"]).is_file())
                    raise RuntimeError("fixture rejects after genuine preparation")

                with (
                    mock.patch.object(
                        uninstall_tasks_module,
                        "prepare_uninstall_handoff",
                        side_effect=reject_after_preparation,
                    ) as prepare,
                    mock.patch.object(
                        uninstall_tasks_module,
                        "rollback_prepared_uninstall",
                        wraps=native_rollback,
                    ) as rollback,
                ):
                    engine = OperationEngine(
                        self.application.context,
                        self.application.store,
                        self.application.registry,
                        supervisor=self.supervisor,
                        task_handler=handler,
                    )
                    engine._execute(operation.id)
                prepare.assert_called_once()
                self.assertEqual(prepare.call_args.kwargs["operation_id"], operation.id)
                rollback.assert_called_once_with(
                    layout=self.layout,
                    operation_id=operation.id,
                )
                failed = self.application.store.get_operation(operation.id)
                self.assertEqual(failed.state, OperationState.FAILED)
                self.assertEqual(failed.recovery["rollback_errors"], [])
                self.assertFalse(destination.exists())
                self.assertEqual(pending_uninstalls(self.layout), ())
                self.assertTrue(self.supervisor.services["fixture.service"].desired_running)
                self.assertEqual(
                    self.supervisor.started,
                    ["fixture.service"] * (attempt + 1),
                )
        self.assertEqual(inspected, [self.layout.data / "user.txt"] * 2)
        self.assertEqual((self.layout.data / "user.txt").read_text(), "preserve me")
        self.assertEqual((self.layout.root / "app" / "software.txt").read_text(), "owned")

    def _run_export_receipt_or_replacement_failure(self, mode):
        destination = Path(self.temporary.name) / f"{mode}.zip"
        plan = self._plan(export_data=str(destination))
        operation, created = self.application.submit_operation(
            plan_id=plan.id,
            plan_digest=plan.digest,
            accepted_confirmations=tuple(item.key for item in plan.confirmations),
            idempotency_key=f"uninstall-{plan.id}",
        )
        self.assertTrue(created)
        published: list[bytes] = []
        native_update = self.application.store.update_operation_task

        def save(operation_id, task_id, **kwargs):
            if (
                mode == "receipt"
                and task_id == "uninstall:export-data"
                and kwargs.get("state") == TaskState.SUCCEEDED
                and not published
            ):
                published.append(destination.read_bytes())
                raise OSError("fixture rejects one completed export receipt")
            return native_update(operation_id, task_id, **kwargs)

        def reject_after_export(_operation, task, _result):
            if mode == "replacement" and task.kind == "export_uninstall_data":
                published.append(destination.read_bytes())
                destination.write_bytes(b"new user replacement")
                raise RuntimeError("fixture fails after destination replacement")

        with mock.patch.object(self.application.store, "update_operation_task", side_effect=save):
            engine = OperationEngine(
                self.application.context,
                self.application.store,
                self.application.registry,
                supervisor=self.supervisor,
                fault_injector=reject_after_export,
            )
            engine._execute(operation.id)
        final = self.application.store.get_operation(operation.id)
        task = next(
            item
            for item in self.application.store.operation_tasks(operation.id)
            if item.task.kind == "export_uninstall_data"
        )
        self.assertEqual(len(published), 1)
        self.assertEqual((self.layout.data / "user.txt").read_text(), "preserve me")
        self.assertEqual((self.layout.root / "app" / "software.txt").read_text(), "owned")
        self.assertEqual(self.supervisor.started, ["fixture.service"])
        self.assertEqual(pending_uninstalls(self.layout), ())
        return final, task, plan, destination, published[0]

    def test_export_receipt_failure_cleans_owned_zip_and_allows_same_destination_retry(self):
        final, task, _plan, destination, _published = (
            self._run_export_receipt_or_replacement_failure("receipt")
        )
        self.assertFalse(destination.exists())
        self.assertEqual(final.state, OperationState.FAILED)
        self.assertEqual(final.recovery["rollback_errors"], [])
        self.assertEqual(task.state, TaskState.ROLLED_BACK)
        self.assertEqual(task.result, {})
        self.assertFalse((self.layout.staging / final.id).exists())
        retry = self._pending_operation(self._plan(export_data=str(destination)))
        self.assertTrue(destination.is_file())
        with zipfile.ZipFile(destination) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual(archive.read("data/user.txt"), b"preserve me")
        self.assertEqual(
            read_uninstall_handoff(self.layout, retry.id)[0].payload.operation_id, retry.id
        )

    def test_export_rollback_preserves_replaced_file_and_recovery_witness(self):
        final, task, plan, destination, published = self._run_export_receipt_or_replacement_failure(
            "replacement"
        )
        self.assertTrue(destination.is_file())
        self.assertEqual(destination.read_bytes(), b"new user replacement")
        self.assertEqual(final.state, OperationState.RECOVERY_REQUIRED)
        self.assertEqual(
            final.recovery["rollback_errors"][0]["error"]["code"], "uninstall_export_changed"
        )
        self.assertEqual(task.state, TaskState.FAILED)
        journal = self.layout.staging / final.id / "uninstall-export.json"
        witness = json.loads(journal.read_text())
        self.assertEqual(witness["operation_id"], final.id)
        self.assertEqual(witness["task_id"], task.task.id)
        self.assertEqual(witness["sha256"], hashlib.sha256(published).hexdigest())
        self.assertEqual(witness["inode"], destination.stat().st_ino)
        execution = OperationTaskContext(
            context=self.application.context,
            store=self.application.store,
            registry=self.application.registry,
            supervisor=self.supervisor,
            operation=final,
            plan=plan,
            prior_results={},
            cancellation=self.application.context.cancellation,
        )
        handler = FilesystemTaskHandler()
        journal.write_text(json.dumps({**witness, "operation_id": "unrelated-operation"}))
        with self.assertRaises(ManagerError) as invalid:
            handler.rollback(execution, task.task, task.result)
        self.assertEqual(invalid.exception.code, "invalid_uninstall_export_journal")
        self.assertEqual(destination.read_bytes(), b"new user replacement")
        journal.write_text(json.dumps(witness))
        held = destination.with_suffix(".held")
        destination.rename(held)
        destination.write_bytes(published)
        with self.assertRaises(ManagerError) as changed:
            handler.rollback(execution, task.task, task.result)
        self.assertEqual(changed.exception.code, "uninstall_export_changed")
        self.assertEqual(destination.read_bytes(), published)
        destination.unlink()
        held.rename(destination)
        destination.write_bytes(published)
        handler.rollback(execution, task.task, task.result)
        self.assertFalse(destination.exists())
        self.assertFalse(journal.exists())
        handler.rollback(execution, task.task, task.result)

    def test_terminal_recovery_required_is_preserved_on_restart_and_direct_execution(self):
        final, _task, _plan, destination, _published = (
            self._run_export_receipt_or_replacement_failure("replacement")
        )
        self.assertEqual(final.state, OperationState.RECOVERY_REQUIRED)
        journal = self.layout.staging / final.id / "uninstall-export.json"
        destination_bytes = destination.read_bytes()
        journal_bytes = journal.read_bytes()
        reopened = create_application(self.temporary.name)
        handler = FilesystemTaskHandler()
        engine = OperationEngine(
            reopened.context,
            reopened.store,
            reopened.registry,
            supervisor=self.supervisor,
            task_handler=handler,
        )
        with mock.patch.object(handler, "execute", wraps=handler.execute) as execute:
            try:
                engine.start()
                engine._execute(final.id)
            finally:
                engine.shutdown(timeout=30)
            execute.assert_not_called()
        self.assertEqual(reopened.store.get_operation(final.id), final)
        self.assertEqual(destination.read_bytes(), destination_bytes)
        self.assertEqual(journal.read_bytes(), journal_bytes)

    def test_export_publication_refuses_a_destination_created_after_review(self):
        # Match the planner's canonical path, including Windows temp aliases.
        destination = (Path(self.temporary.name) / "collision.zip").resolve(strict=False)
        plan = self._plan(export_data=str(destination))
        operation, created = self.application.submit_operation(
            plan_id=plan.id,
            plan_digest=plan.digest,
            accepted_confirmations=tuple(item.key for item in plan.confirmations),
            idempotency_key=f"uninstall-{plan.id}",
        )
        self.assertTrue(created)
        native_replace = uninstall_module.os.replace
        native_link = uninstall_module.os.link
        native_publish = getattr(FilesystemTaskHandler, "_publish_export", None)
        collisions: list[Path] = []

        def publish(source, target, native, **kwargs):
            if Path(target) == destination and not collisions:
                destination.write_bytes(b"external file wins publication race")
                collisions.append(destination)
            return native(source, target, **kwargs)

        def reject_after_export(_operation, task, _result):
            if task.kind == "export_uninstall_data":
                raise RuntimeError("fixture after export")

        def publish_export(source, target):
            assert native_publish is not None
            return publish(source, target, native_publish)

        with (
            mock.patch.object(
                FilesystemTaskHandler, "_publish_export", side_effect=publish_export, create=True
            ),
            mock.patch.object(
                uninstall_module.os,
                "replace",
                side_effect=lambda source, target, **kwargs: publish(
                    source, target, native_replace, **kwargs
                ),
            ),
            mock.patch.object(
                uninstall_module.os,
                "link",
                side_effect=lambda source, target, **kwargs: publish(
                    source, target, native_link, **kwargs
                ),
            ),
        ):
            engine = OperationEngine(
                self.application.context,
                self.application.store,
                self.application.registry,
                supervisor=self.supervisor,
                fault_injector=reject_after_export,
            )
            engine._execute(operation.id)
        self.assertEqual(collisions, [destination])
        self.assertTrue(destination.is_file())
        self.assertEqual(destination.read_bytes(), b"external file wins publication race")
        failed = self.application.store.get_operation(operation.id)
        self.assertEqual(failed.state, OperationState.FAILED)
        self.assertEqual(failed.error_code, "export_destination_exists")
        self.assertEqual(failed.recovery["rollback_errors"], [])
        self.assertFalse((self.layout.staging / operation.id).exists())
        self.assertEqual((self.layout.data / "user.txt").read_text(), "preserve me")

    def test_export_rollback_without_journal_preserves_unverified_destination(self):
        destination = Path(self.temporary.name) / "legacy-export.zip"
        plan = self._plan(export_data=str(destination))
        operation, _created = self.application.submit_operation(
            plan_id=plan.id,
            plan_digest=plan.digest,
            accepted_confirmations=tuple(item.key for item in plan.confirmations),
            idempotency_key=f"uninstall-{plan.id}",
        )
        task = next(item for item in plan.tasks if item.kind == "export_uninstall_data")
        execution = OperationTaskContext(
            context=self.application.context,
            store=self.application.store,
            registry=self.application.registry,
            supervisor=self.supervisor,
            operation=operation,
            plan=plan,
            prior_results={},
            cancellation=self.application.context.cancellation,
        )
        destination.write_bytes(b"unverified external contents")
        handler = FilesystemTaskHandler()
        handler.rollback(execution, task, {})
        self.assertEqual(destination.read_bytes(), b"unverified external contents")
        receipt = {"created": True, "destination": str(destination)}
        with self.assertRaises(ManagerError) as unverified:
            handler.rollback(execution, task, receipt)
        self.assertEqual(unverified.exception.code, "uninstall_export_ownership_unverified")
        self.assertEqual(destination.read_bytes(), b"unverified external contents")
        destination.unlink()
        handler.rollback(execution, task, receipt)
        handler.rollback(execution, task, {})

    def test_export_native_publication_preserves_identity_and_refuses_existing_file(self):
        source = Path(self.temporary.name) / "native-source.zip"
        destination = Path(self.temporary.name) / "native-destination.zip"
        source.write_bytes(b"verified ZIP candidate")
        witness = source.stat()
        FilesystemTaskHandler._publish_export(source, destination)
        self.assertEqual(destination.read_bytes(), b"verified ZIP candidate")
        self.assertEqual(
            (destination.stat().st_dev, destination.stat().st_ino), (witness.st_dev, witness.st_ino)
        )
        if source.exists():
            source.unlink()
        source.write_bytes(b"another candidate")
        with self.assertRaises(FileExistsError):
            FilesystemTaskHandler._publish_export(source, destination)
        self.assertEqual(destination.read_bytes(), b"verified ZIP candidate")
        self.assertEqual(source.read_bytes(), b"another candidate")

    @unittest.skipUnless(
        uninstall_module.sys.platform.startswith("linux"), "Linux publication fallback"
    )
    def test_export_publication_fallback_remains_exclusive(self):
        for mode in ("missing_symbol", "unsupported_flag"):
            with self.subTest(mode=mode):
                source = Path(self.temporary.name) / f"{mode}-source.zip"
                destination = Path(self.temporary.name) / f"{mode}-destination.zip"
                source.write_bytes(b"fallback candidate")
                library = (
                    object()
                    if mode == "missing_symbol"
                    else mock.Mock(renameat2=mock.Mock(return_value=-1))
                )
                with (
                    mock.patch.object(uninstall_tasks_module.ctypes, "CDLL", return_value=library),
                    mock.patch.object(
                        uninstall_tasks_module.ctypes,
                        "get_errno",
                        return_value=uninstall_module.errno.EINVAL,
                    ),
                ):
                    FilesystemTaskHandler._publish_export(source, destination)
                    self.assertEqual(destination.read_bytes(), b"fallback candidate")
                    self.assertEqual(destination.stat().st_ino, source.stat().st_ino)
                    with self.assertRaises(FileExistsError):
                        FilesystemTaskHandler._publish_export(source, destination)
                    self.assertEqual(destination.read_bytes(), b"fallback candidate")

    @unittest.skipUnless(
        uninstall_module.sys.platform.startswith("linux"), "Linux publication errors"
    )
    def test_export_publication_propagates_native_denial_without_fallback(self):
        source = Path(self.temporary.name) / "denied-source.zip"
        destination = Path(self.temporary.name) / "denied-destination.zip"
        source.write_bytes(b"preserve denied candidate")
        library = mock.Mock(renameat2=mock.Mock(return_value=-1))
        with (
            mock.patch.object(uninstall_tasks_module.ctypes, "CDLL", return_value=library),
            mock.patch.object(
                uninstall_tasks_module.ctypes,
                "get_errno",
                return_value=uninstall_module.errno.EACCES,
            ),
            mock.patch.object(uninstall_tasks_module.os, "link") as link,
        ):
            with self.assertRaises(PermissionError):
                FilesystemTaskHandler._publish_export(source, destination)
        link.assert_not_called()
        self.assertFalse(destination.exists())
        self.assertEqual(source.read_bytes(), b"preserve denied candidate")

    @unittest.skipIf(os.name == "nt", "requires portable symlink creation")
    def test_a_link_in_data_is_counted_when_kept_and_refused_when_exported_or_deleted(
        self,
    ):
        elsewhere = Path(self.temporary.name) / "other-drive"
        elsewhere.mkdir()
        (elsewhere / "kept.wav").write_bytes(b"audio")
        (self.layout.data / "models").mkdir()
        link = self.layout.data / "models" / "external"
        link.symlink_to(elsewhere, target_is_directory=True)

        plan = self._plan()
        self.assertEqual(
            plan.impacts["uninstall"]["data_path"],
            str(self.layout.data),
        )
        for choice in (
            {"purge_data": True},
            {"export_data": str(Path(self.temporary.name) / "export.zip")},
        ):
            with self.assertRaises(ManagerError) as raised:
                self._plan(**choice)
            self.assertIn(str(link), raised.exception.message)
            self.assertIn("Remove the link", raised.exception.message)
            self.assertEqual(raised.exception.details["path"], str(link))
        self.assertEqual((elsewhere / "kept.wav").read_bytes(), b"audio")

    @unittest.skipIf(os.name == "nt", "requires portable symlink creation")
    def test_a_link_in_legacy_data_is_left_in_place_and_listed(self):
        elsewhere = Path(self.temporary.name) / "legacy-drive"
        elsewhere.mkdir()
        (elsewhere / "model.bin").write_bytes(b"models")
        (self.layout.root / "models").mkdir()
        link = self.layout.root / "models" / "linked"
        link.symlink_to(elsewhere, target_is_directory=True)

        inventory = legacy_data_inventory(self.layout)
        self.assertIn(str(link), inventory.as_dict()["links"])
        result = reconcile_legacy_data(self.layout, inventory=inventory)
        self.assertEqual(result["links"], [str(link)])
        self.assertTrue(link.is_symlink())
        self.assertEqual((elsewhere / "model.bin").read_bytes(), b"models")

    @unittest.skipIf(os.name == "nt", "requires portable symlink creation")
    def test_a_junction_like_folder_is_not_followed_even_if_walk_descends(self):
        elsewhere = Path(self.temporary.name) / "other-drive"
        elsewhere.mkdir()
        (elsewhere / "big.wav").write_bytes(b"audio")
        (self.layout.data / "models").mkdir()
        (self.layout.data / "models" / "linked").symlink_to(elsewhere, target_is_directory=True)
        real_walk = os.walk

        with mock.patch.object(
            lifecycle_module.os,
            "walk",
            lambda root, *_a, **_k: real_walk(root, followlinks=True),
        ):
            plan = self._plan()
        # user.txt and the link itself; the target's file is never counted.
        self.assertEqual(plan.impacts["uninstall"]["data_files"], 2)

    @unittest.skipIf(os.name == "nt", "requires portable symlink creation")
    def test_a_linked_inventory_item_stays_in_place_and_is_listed(self):
        elsewhere = Path(self.temporary.name) / "legacy-drive"
        elsewhere.mkdir()
        (elsewhere / "model.bin").write_bytes(b"models")
        link = self.layout.root / "models"
        link.symlink_to(elsewhere, target_is_directory=True)

        inventory = legacy_data_inventory(self.layout)
        self.assertIn(str(link), inventory.as_dict()["links"])
        result = reconcile_legacy_data(self.layout, inventory=inventory)
        self.assertEqual(result["created"], [])
        self.assertIn(str(link), result["links"])
        self.assertTrue(link.is_symlink())
        self.assertFalse((self.layout.data / "models" / "model.bin").exists())
        self.assertEqual((elsewhere / "model.bin").read_bytes(), b"models")

    @unittest.skipIf(os.name == "nt", "requires portable symlink creation")
    def test_data_under_a_folder_that_leads_out_stays_there_and_is_listed(self):
        elsewhere = Path(self.temporary.name) / "other-installation"
        (elsewhere / "models").mkdir(parents=True)
        (elsewhere / "models" / "model.bin").write_bytes(b"models")
        link = self.layout.root / "Pandrator"
        link.symlink_to(elsewhere, target_is_directory=True)

        inventory = legacy_data_inventory(self.layout)
        self.assertEqual(inventory.as_dict()["links"], [str(link)])
        result = reconcile_legacy_data(self.layout, inventory=inventory)
        self.assertEqual(result["created"], [])
        self.assertFalse((self.layout.data / "models" / "model.bin").exists())

    @unittest.skipIf(os.name == "nt", "requires portable symlink creation")
    def test_the_stock_model_is_left_out_behind_a_link_too(self):
        stock = "tts_models--multilingual--multi-dataset--xtts_v2"
        cache = self.layout.root / "cache-of-models" / "stock"
        cache.mkdir(parents=True)
        (cache / "model.pth").write_bytes(b"the downloaded model")
        models = self.layout.root / "xtts2_api" / "xtts_models"
        (models / "MyVoice").mkdir(parents=True)
        (models / "MyVoice" / "model.pth").write_bytes(b"trained")
        (models / stock).symlink_to(cache, target_is_directory=True)

        reconcile_legacy_data(self.layout, inventory=legacy_data_inventory(self.layout))
        copied = self.layout.data / "models" / "xtts"
        self.assertTrue((copied / "MyVoice" / "model.pth").is_file())
        self.assertFalse((copied / stock).exists())

    def test_a_library_left_in_the_middle_of_a_change_is_copied_without_it(self):
        folder = Path(self.temporary.name) / "interrupted"
        folder.mkdir()
        library = folder / "pandrator.sqlite3"
        with closing(sqlite3.connect(library)) as database:
            database.execute("PRAGMA journal_mode=DELETE")
            database.execute("CREATE TABLE kept (value TEXT)")
            database.executemany("INSERT INTO kept VALUES (?)", [("before",)] * 2_000)
            database.commit()
            # A small cache makes SQLite write the change before its commit.
            database.execute("PRAGMA cache_size=1")
            database.execute("UPDATE kept SET value = 'half done'")
            left = Path(self.temporary.name) / "left"
            left.mkdir()
            for path in (library, Path(f"{library}-journal")):
                shutil.copyfile(path, left / path.name)
            database.rollback()
        source = left / library.name
        source.chmod(0o600)
        before = source.read_bytes()

        destination = Path(self.temporary.name) / "copy" / library.name
        legacy_data_module._copy_file(source, destination)

        with closing(sqlite3.connect(destination)) as database:
            values = database.execute("SELECT DISTINCT value FROM kept").fetchall()
        self.assertEqual(values, [("before",)])
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual([path.name for path in destination.parent.iterdir()], [library.name])
        if os.name != "nt":
            self.assertEqual(destination.stat().st_mode & 0o777, 0o600)

    def test_a_library_protected_against_writing_can_be_used_after_the_copy(self):
        source = Path(self.temporary.name) / "protected" / "pandrator.sqlite3"
        source.parent.mkdir()
        with closing(sqlite3.connect(source)) as database:
            database.execute("CREATE TABLE kept (value TEXT)")
            database.commit()
        source.chmod(0o444)
        self.addCleanup(source.chmod, 0o644)
        destination = Path(self.temporary.name) / "copy" / source.name
        legacy_data_module._copy_file(source, destination)
        with closing(sqlite3.connect(destination)) as database:
            database.execute("INSERT INTO kept VALUES ('new')")
            database.commit()
        self.assertFalse(source.stat().st_mode & 0o200)

    def test_a_copy_that_is_read_only_is_taken_back(self):
        copy = self.layout.data / "voices" / "one.wav"
        copy.parent.mkdir(parents=True)
        copy.write_bytes(b"voice")
        copy.chmod(0o444)
        unlink = Path.unlink

        def as_on_windows(path, missing_ok=False):
            if not path.stat().st_mode & 0o200:
                raise PermissionError(13, "Access is denied", str(path))
            unlink(path, missing_ok=missing_ok)

        with mock.patch.object(Path, "unlink", as_on_windows):
            legacy_data_module.rollback_legacy_data(self.layout, {"created": [str(copy)]})
        self.assertFalse(copy.parent.exists())

    @unittest.skipIf(os.name == "nt", "requires portable symlink creation")
    def test_a_link_inside_the_workspace_is_followed(self):
        training = self.layout.root / "Pandrator" / "trained"
        training.mkdir(parents=True)
        (training / "voice.pth").write_bytes(b"trained model")
        link = self.layout.root / "models"
        link.symlink_to(training, target_is_directory=True)

        inventory = legacy_data_inventory(self.layout)
        self.assertIn(str(link), inventory.as_dict()["links"])
        result = reconcile_legacy_data(self.layout, inventory=inventory)
        self.assertEqual(
            (self.layout.data / "models" / "voice.pth").read_bytes(),
            b"trained model",
        )
        self.assertIn(str(link), result["links"])

    @unittest.skipIf(os.name == "nt", "requires portable symlink creation")
    def test_a_link_to_another_inventory_item_does_not_hide_it(self):
        repository = self.layout.root / "Pandrator"
        models = repository / "models"
        models.mkdir(parents=True)
        (models / "voice.pth").write_bytes(b"trained model")
        link = self.layout.root / "models"
        link.symlink_to(models, target_is_directory=True)

        inventory = legacy_data_inventory(self.layout)
        self.assertIn(str(link), inventory.as_dict()["links"])
        self.assertEqual({item.source for item in inventory.items}, {link, models})
        result = reconcile_legacy_data(self.layout, inventory=inventory)
        self.assertEqual(
            (self.layout.data / "models" / "voice.pth").read_bytes(),
            b"trained model",
        )
        self.assertEqual(result["conflicts"], [])

    @unittest.skipIf(os.name == "nt", "Windows has no links that lead to themselves")
    def test_a_link_that_leads_to_itself_does_not_stop_the_inventory(self) -> None:
        models = self.layout.root / "Pandrator" / "models"
        models.mkdir(parents=True)
        (models / "voice.bin").write_bytes(b"voice")
        (models / "broken").symlink_to("broken")
        outputs = self.layout.root / "Pandrator" / "Outputs"
        outputs.symlink_to("Outputs")

        inventory = legacy_data_inventory(self.layout)

        self.assertIn(str(models / "broken"), inventory.links)
        self.assertIn(str(outputs), inventory.links)
        reconcile_legacy_data(self.layout, inventory=inventory)
        self.assertEqual((self.layout.data / "models" / "voice.bin").read_bytes(), b"voice")

    @unittest.skipIf(os.name == "nt", "requires portable symlink creation")
    def test_links_inside_an_item_do_not_loop_and_file_links_are_copied(self):
        models = self.layout.root / "models"
        trained = models / "trained"
        trained.mkdir(parents=True)
        (trained / "voice.pth").write_bytes(b"trained model")
        (models / "back").symlink_to(models, target_is_directory=True)
        (models / "alias.pth").symlink_to(trained / "voice.pth")

        inventory = legacy_data_inventory(self.layout)
        reconcile_legacy_data(self.layout, inventory=inventory)
        self.assertEqual(
            (self.layout.data / "models" / "trained" / "voice.pth").read_bytes(),
            b"trained model",
        )
        self.assertEqual(
            (self.layout.data / "models" / "alias.pth").read_bytes(),
            b"trained model",
        )
        self.assertFalse((self.layout.data / "models" / "back").exists())

    @unittest.skipIf(os.name == "nt", "requires portable symlink creation")
    def test_preserve_data_uninstall_saves_a_model_reached_through_a_link(self):
        legacy = self.layout.root / "Pandrator"
        trained = legacy / "trained"
        trained.mkdir(parents=True)
        (trained / "voice.pth").write_bytes(b"trained model")
        (legacy / "models").symlink_to(trained, target_is_directory=True)
        self.application.store.record_owned_path(
            legacy,
            owner_kind="legacy_component",
            owner_id="pandrator",
            evidence={"markers": ["Pandrator/pyproject.toml"]},
        )

        plan = self._plan()
        operation = self._pending_operation(plan)
        with mock.patch.object(
            uninstall_module,
            "_wait_for_old_manager",
        ):
            result = uninstall_module.run_uninstall_handoff(
                self.layout.workspace,
                operation.id,
            )
        self.assertEqual(result, 0)
        self.assertFalse(legacy.exists())
        self.assertEqual(
            (self.layout.data / "models" / "voice.pth").read_bytes(),
            b"trained model",
        )
        clear_uninstall_status(self.layout, operation.id)

    @unittest.skipIf(os.name == "nt", "requires portable symlink creation")
    def test_an_item_link_to_a_file_inside_the_workspace_is_copied(self):
        (self.layout.root / "Pandrator").mkdir(parents=True)
        target = self.layout.root / "Pandrator" / "other.json"
        target.write_bytes(b'{"old": true}')
        link = self.layout.root / "config.json"
        link.symlink_to(target)

        inventory = legacy_data_inventory(self.layout)
        self.assertIn(str(link), inventory.as_dict()["links"])
        reconcile_legacy_data(self.layout, inventory=inventory)
        self.assertEqual(
            (self.layout.data / "config.json").read_bytes(),
            b'{"old": true}',
        )
        self.assertGreaterEqual(inventory.size_bytes, len(b'{"old": true}'))
        first_digest = inventory.revision_digest
        target.write_bytes(b'{"updated": true}')
        second = legacy_data_inventory(self.layout)
        self.assertGreaterEqual(second.size_bytes, len(b'{"updated": true}'))
        self.assertNotEqual(first_digest, second.revision_digest)

    @unittest.skipIf(os.name == "nt", "requires portable symlink creation")
    def test_a_file_link_inside_an_item_uses_the_target_fingerprint(self):
        models = self.layout.root / "models"
        models.mkdir()
        target = self.layout.root / "Pandrator" / "trained" / "voice.pth"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"trained model")
        (models / "alias.pth").symlink_to(target)

        first = legacy_data_inventory(self.layout)
        self.assertEqual(first.size_bytes, len(b"trained model"))
        target.write_bytes(b"trained model with more bytes")
        second = legacy_data_inventory(self.layout)
        self.assertEqual(second.size_bytes, len(b"trained model with more bytes"))
        self.assertNotEqual(first.revision_digest, second.revision_digest)

    @unittest.skipIf(os.name == "nt", "requires portable symlink creation")
    def test_broken_links_inside_the_workspace_are_listed_and_left(self):
        link = self.layout.root / "models"
        link.symlink_to(self.layout.root / "missing")
        outputs = self.layout.root / "Pandrator" / "Outputs"
        outputs.mkdir(parents=True)
        dangling = outputs / "dangling"
        dangling.symlink_to(self.layout.root / "also-missing")

        inventory = legacy_data_inventory(self.layout)
        self.assertIn(str(link), inventory.as_dict()["links"])
        self.assertIn(str(dangling), inventory.as_dict()["links"])
        result = reconcile_legacy_data(self.layout, inventory=inventory)
        self.assertEqual(result["created"], [])
        self.assertIn(str(link), result["links"])
        self.assertIn(str(dangling), result["links"])

    @unittest.skipIf(os.name == "nt", "requires portable symlink creation")
    def test_links_to_ancestors_or_the_data_folder_are_not_followed(self):
        models = self.layout.root / "Pandrator" / "models"
        models.mkdir(parents=True)
        (models / "up").symlink_to(self.layout.root)
        (models / "to-data").symlink_to(self.layout.data)
        external = self.layout.root / "Pandrator" / "external"
        external.mkdir()
        (external / "into-data").symlink_to(self.layout.data)
        (self.layout.data / "keep.txt").write_text("data", encoding="utf-8")
        link = self.layout.root / "models"
        link.symlink_to(external)

        inventory = legacy_data_inventory(self.layout)
        result = reconcile_legacy_data(self.layout, inventory=inventory)
        self.assertEqual(result["created"], [])
        self.assertIn(str(link), result["links"])
        self.assertIn(str(external / "into-data"), result["links"])
        self.assertEqual(
            (self.layout.data / "keep.txt").read_text(encoding="utf-8"),
            "data",
        )
        self.assertFalse((self.layout.data / "Pandrator").exists())
        self.assertFalse((self.layout.data / "models" / "up").exists())
        self.assertFalse((self.layout.data / "models" / "to-data").exists())

        inventory = legacy_data_inventory(self.layout)
        (models / "up").unlink()
        (models / "to-data").unlink()
        link.unlink()
        link.symlink_to(models, target_is_directory=True)
        result = reconcile_legacy_data(self.layout)
        self.assertEqual(result["created"], [])
        self.assertIn(str(link), result["links"])
        self.assertFalse((self.layout.data / "Pandrator").exists())

    def test_default_plan_preserves_data_and_purge_needs_second_confirmation(self):
        preserved = self._plan()
        self.assertTrue(preserved.impacts["uninstall"]["preserve_data"])
        self.assertFalse(preserved.impacts["uninstall"]["purge_data"])
        self.assertEqual(
            [item.key for item in preserved.confirmations],
            ["uninstall:software"],
        )

        purged = self._plan(purge_data=True)
        self.assertFalse(purged.impacts["uninstall"]["preserve_data"])
        self.assertEqual(
            [item.key for item in purged.confirmations],
            ["uninstall:software", "uninstall:purge-data"],
        )

    def test_authenticated_api_creates_an_idempotent_uninstall_plan(self):
        self.application.instance_id = "uninstall-api"
        api = create_api(
            self.application,
            self.supervisor,
            client_secret="s" * 43,
        )
        client = api.test_client()
        headers = {
            "Authorization": f"Bearer {'s' * 43}",
            "Idempotency-Key": "uninstall-plan",
        }
        first = client.post(
            "/v1/uninstall/plans",
            headers=headers,
            json={"purge_data": False},
        )
        replay = client.post(
            "/v1/uninstall/plans",
            headers=headers,
            json={"purge_data": False},
        )
        self.assertEqual(first.status_code, 201)
        self.assertEqual(first.get_json()["id"], replay.get_json()["id"])
        self.assertEqual(first.get_json()["kind"], "uninstall")

    def test_pending_descriptor_is_authenticated_and_excludes_preserved_data(self):
        plan = self._plan()
        operation = self._pending_operation(plan)
        self.assertEqual(pending_uninstalls(self.layout), (operation.id,))
        envelope, _ = read_uninstall_handoff(
            self.layout,
            operation.id,
        )
        self.assertFalse(envelope.payload.purge_data)
        data = self.layout.data.resolve(strict=False)
        self.assertFalse(
            any(
                Path(target).resolve(strict=False) == data
                or self.layout.contains(data, Path(target))
                for target in envelope.payload.targets
            )
        )

        external = uninstall_module._external_descriptor_path(
            self.layout,
            operation.id,
        )
        tampered = json.loads(external.read_text(encoding="utf-8"))
        tampered["payload"]["purge_data"] = True
        external.write_text(json.dumps(tampered), encoding="utf-8")
        with self.assertRaisesRegex(Exception, "authentication"):
            read_uninstall_handoff(self.layout, operation.id)

    def test_native_uninstall_stages_digest_verified_external_launcher(self):
        suffix = ".exe" if uninstall_module.os.name == "nt" else ""
        source = Path(self.temporary.name) / f"bootstrap{suffix}"
        source.write_bytes(b"native launcher fixture")
        installed = install_stable_launcher(
            self.layout,
            source=source,
        )

        operation = self._pending_operation(self._plan())
        envelope, _ = read_uninstall_handoff(self.layout, operation.id)
        payload = envelope.payload
        self.assertEqual(payload.cleanup_mode, "native_launcher")
        self.assertEqual(payload.cleanup_sha256, installed.sha256)
        cleanup = Path(payload.cleanup_executable)
        self.assertTrue(cleanup.is_file())
        self.assertFalse(self.layout.contains(self.layout.root, cleanup))
        self.assertEqual(cleanup.read_bytes(), source.read_bytes())

    def test_control_paths_reject_traversal_and_non_directory_redirection(self):
        with self.assertRaisesRegex(Exception, "filesystem-safe"):
            read_uninstall_status(self.layout, "../outside")

        control = uninstall_module.uninstall_control_root(self.layout)
        control.write_text("not a directory", encoding="utf-8")
        with self.assertRaisesRegex(Exception, "real directory"):
            pending_uninstalls(self.layout)

    def _assert_rollback_rejects_control_redirection(self, *, symlink: bool) -> None:
        operation = self._pending_operation(self._plan())
        control = uninstall_module.uninstall_control_root(self.layout)
        saved = control.with_name(control.name + ".saved")
        control.rename(saved)
        if symlink:
            control.symlink_to(saved, target_is_directory=True)
        else:
            control.write_text("not a directory", encoding="utf-8")
        witnesses = [
            uninstall_module._state_descriptor_path(self.layout, operation.id),
            *saved.iterdir(),
        ]
        before = {
            path: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in witnesses
            if path.is_file()
        }
        error: Exception | None = None
        try:
            uninstall_module.rollback_prepared_uninstall(
                layout=self.layout,
                operation_id=operation.id,
            )
        except Exception as failure:
            error = failure
        after = {
            path: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in witnesses
            if path.is_file()
        }
        self.assertEqual(after, before)
        assert isinstance(error, ManagerError)
        self.assertEqual(error.code, "unsafe_uninstall_control")

        control.unlink()
        saved.rename(control)
        envelope, _secret = read_uninstall_handoff(self.layout, operation.id)
        self.assertEqual(envelope.payload.operation_id, operation.id)
        uninstall_module.rollback_prepared_uninstall(
            layout=self.layout,
            operation_id=operation.id,
        )
        self.assertFalse(control.exists())
        self.assertFalse(witnesses[0].exists())

    def test_rollback_preserves_controls_before_rejecting_non_directory_root(self):
        self._assert_rollback_rejects_control_redirection(symlink=False)

    @unittest.skipIf(uninstall_module.os.name == "nt", "requires portable symlink creation")
    def test_rollback_preserves_controls_before_rejecting_symlink_root(self):
        self._assert_rollback_rejects_control_redirection(symlink=True)

    def test_prepared_rollback_removes_only_controls_and_is_idempotent(self):
        operation = self._pending_operation(self._plan())
        control = uninstall_module.uninstall_control_root(self.layout)
        state = uninstall_module._state_descriptor_path(self.layout, operation.id)
        user_file = self.layout.data / "user.txt"
        software_file = self.layout.root / "app" / "software.txt"
        self.assertTrue(control.is_dir())
        self.assertTrue(state.is_file())
        before = (user_file.read_bytes(), software_file.read_bytes())
        for operation_id in (operation.id, operation.id, "never-prepared"):
            uninstall_module.rollback_prepared_uninstall(
                layout=self.layout,
                operation_id=operation_id,
            )
            self.assertFalse(control.exists())
            self.assertFalse(state.exists())
            self.assertEqual((user_file.read_bytes(), software_file.read_bytes()), before)

    def test_quarantine_cleanup_retries_when_a_child_disappears(self):
        quarantine = Path(self.temporary.name) / "quarantine-race"
        quarantine.mkdir()
        child = quarantine / "cached-artifact.zip"
        child.write_bytes(b"artifact")
        original = control_files_module.shutil.rmtree
        calls = 0

        def flaky(path):
            nonlocal calls
            calls += 1
            if calls == 1:
                child.unlink()
                raise FileNotFoundError(str(child))
            return original(path)

        with mock.patch.object(
            control_files_module.shutil,
            "rmtree",
            side_effect=flaky,
        ):
            uninstall_module._remove_quarantine(quarantine)

        self.assertEqual(calls, 2)
        self.assertFalse(quarantine.exists())

    @unittest.skipUnless(
        uninstall_module.os.name == "nt",
        "Windows-only transient file-lock behavior",
    )
    def test_quarantine_cleanup_retries_transient_windows_file_lock(self):
        quarantine = Path(self.temporary.name) / "quarantine-lock"
        quarantine.mkdir()
        (quarantine / "cached-artifact.zip").write_bytes(b"artifact")
        original = control_files_module.shutil.rmtree
        calls = 0

        def flaky(path):
            nonlocal calls
            calls += 1
            if calls == 1:
                error = PermissionError("temporarily locked")
                error.winerror = 32
                raise error
            return original(path)

        with (
            mock.patch.object(
                control_files_module.shutil,
                "rmtree",
                side_effect=flaky,
            ),
            mock.patch.object(uninstall_module.time, "sleep"),
        ):
            uninstall_module._remove_quarantine(quarantine)

        self.assertEqual(calls, 2)
        self.assertFalse(quarantine.exists())

    @unittest.skipUnless(
        uninstall_module.os.name == "nt",
        "Windows extended-length path behavior",
    )
    def test_quarantine_cleanup_handles_paths_beyond_max_path(self):
        quarantine = Path(self.temporary.name) / "quarantine-long-path"
        deep = quarantine
        while len(str(deep / "artifact.zip")) <= 270:
            deep /= "release-cache-segment"
        extended = "\\\\?\\" + str(deep.resolve(strict=False))
        uninstall_module.os.makedirs(extended)
        artifact = extended + "\\artifact.zip"
        with open(artifact, "wb") as handle:
            handle.write(b"artifact")
        self.assertGreater(len(str(deep / "artifact.zip")), 260)

        uninstall_module._remove_quarantine(quarantine)

        self.assertFalse(quarantine.exists())

    def test_clear_status_recovers_exact_quarantine_residue_first(self):
        operation_id = "recover-residue"
        control = uninstall_module._safe_control_root(
            self.layout,
            create=True,
        )
        quarantine = control / f"{operation_id}.quarantine"
        quarantine.mkdir()
        (quarantine / "cached-artifact.zip").write_bytes(b"artifact")
        uninstall_module._write_status(
            uninstall_module.uninstall_status_path(
                self.layout,
                operation_id,
            ),
            {
                "status": "succeeded_with_cleanup_residue",
                "operation_id": operation_id,
                "cleanup_residue": str(quarantine),
                "message": "temporarily locked",
            },
        )

        status = clear_uninstall_status(self.layout, operation_id)

        assert status is not None
        self.assertEqual(status["status"], "succeeded")
        self.assertIsNone(status["cleanup_residue"])
        self.assertFalse(quarantine.exists())
        self.assertIsNone(read_uninstall_status(self.layout, operation_id))

    def test_a_menu_entry_that_could_not_be_removed_is_tried_again(self):
        operation_id = "menu-left"
        workspace = Path(self.temporary.name) / "removed"
        workspace.mkdir()
        layout = WorkspaceLayout.from_value(workspace)
        uninstall_module._safe_control_root(layout, create=True)
        payload = mock.Mock(purge_data=False, export_data=None, cleanup_executable="helper")
        quarantine = Path(self.temporary.name) / "nothing.quarantine"
        remove = mock.Mock(side_effect=PermissionError("menu is read-only"))
        login = mock.Mock()
        with (
            mock.patch.object(uninstall_module, "remove_desktop_entry", remove),
            mock.patch.object(uninstall_module, "configure_tray_autostart", login),
            mock.patch.object(uninstall_module, "_retire_cleanup_runtime", return_value=None),
        ):
            finished = uninstall_module._finish_uninstall(layout, payload, operation_id, quarantine)
            self.assertEqual("succeeded_with_cleanup_residue", finished["status"])
            self.assertIn("menu is read-only", finished["message"])
            uninstall_module._write_status(
                uninstall_module.uninstall_status_path(layout, operation_id),
                finished,
            )
            still = clear_uninstall_status(layout, operation_id)
            assert still is not None
            self.assertEqual("succeeded_with_cleanup_residue", still["status"])
            remove.side_effect = None
            cleared = clear_uninstall_status(layout, operation_id)
        assert cleared is not None
        self.assertEqual("succeeded", cleared["status"])
        self.assertIsNone(read_uninstall_status(layout, operation_id))

    def test_clear_status_preserves_unexpected_residue_journal(self):
        operation_id = "unexpected-residue"
        control = uninstall_module._safe_control_root(
            self.layout,
            create=True,
        )
        outside = Path(self.temporary.name) / "do-not-delete"
        outside.write_text("keep", encoding="utf-8")
        status_path = uninstall_module.uninstall_status_path(
            self.layout,
            operation_id,
        )
        uninstall_module._write_status(
            status_path,
            {
                "status": "succeeded_with_cleanup_residue",
                "operation_id": operation_id,
                "cleanup_residue": str(outside),
                "message": "unexpected path",
            },
        )

        status = clear_uninstall_status(self.layout, operation_id)

        assert status is not None
        self.assertEqual(
            status["status"],
            "succeeded_with_cleanup_residue",
        )
        self.assertTrue(outside.is_file())
        self.assertTrue(status_path.is_file())
        self.assertTrue(control.is_dir())

    def test_clear_status_retries_a_locked_helper_log(self):
        operation_id = "locked-log"
        control = uninstall_module._safe_control_root(
            self.layout,
            create=True,
        )
        status_path = uninstall_module.uninstall_status_path(
            self.layout,
            operation_id,
        )
        uninstall_module._write_status(
            status_path,
            {
                "status": "succeeded",
                "operation_id": operation_id,
            },
        )
        log = control / "uninstall.log"
        log.write_text("finished", encoding="utf-8")
        original_unlink = Path.unlink
        attempts = 0

        def transient_unlink(path, *args, **kwargs):
            nonlocal attempts
            if path == log and attempts == 0:
                attempts += 1
                raise PermissionError(
                    uninstall_module.errno.EACCES,
                    "helper still owns stdout",
                )
            if path == log:
                attempts += 1
            return original_unlink(path, *args, **kwargs)

        with (
            mock.patch.object(uninstall_module.os, "name", "nt"),
            mock.patch.object(Path, "unlink", transient_unlink),
            mock.patch.object(uninstall_module.time, "sleep") as sleep,
        ):
            status = clear_uninstall_status(self.layout, operation_id)

        assert status is not None
        self.assertEqual(status["status"], "succeeded")
        self.assertEqual(attempts, 2)
        sleep.assert_called_once()
        self.assertFalse(status_path.exists())
        self.assertFalse(control.exists())

    def test_clear_status_keeps_journal_if_log_cannot_be_removed(self):
        operation_id = "blocked-log"
        control = uninstall_module._safe_control_root(
            self.layout,
            create=True,
        )
        status_path = uninstall_module.uninstall_status_path(
            self.layout,
            operation_id,
        )
        uninstall_module._write_status(
            status_path,
            {
                "status": "succeeded",
                "operation_id": operation_id,
            },
        )
        log = control / "uninstall.log"
        log.write_text("finished", encoding="utf-8")
        original_unlink = Path.unlink

        def blocked_unlink(path, *args, **kwargs):
            if path == log:
                raise PermissionError(
                    uninstall_module.errno.EACCES,
                    "unexpected permanent lock",
                )
            return original_unlink(path, *args, **kwargs)

        with (
            mock.patch.object(uninstall_module.os, "name", "posix"),
            mock.patch.object(Path, "unlink", blocked_unlink),
        ):
            status = clear_uninstall_status(self.layout, operation_id)

        assert status is not None
        self.assertEqual(status["status"], "succeeded")
        self.assertTrue(status_path.is_file())
        self.assertTrue(log.is_file())
        clear_uninstall_status(self.layout, operation_id)
        self.assertFalse(control.exists())

    def test_clear_status_leaves_the_script_to_a_helper_that_still_runs(self):
        operation_id = "running-helper"
        uninstall_module._safe_control_root(self.layout, create=True)
        launcher = uninstall_module._cleanup_launcher_path(self.layout, operation_id)
        launcher.write_bytes(b"helper")
        script = uninstall_module._cleanup_script_path(self.layout, operation_id)
        script.write_text("waits for the helper", encoding="utf-8")
        uninstall_module._write_status(
            uninstall_module.uninstall_status_path(self.layout, operation_id),
            {"status": "succeeded", "operation_id": operation_id},
        )
        original_unlink = Path.unlink

        def locked_launcher(path, *args, **kwargs):
            if path == launcher:
                raise PermissionError(uninstall_module.errno.EACCES, "still running")
            return original_unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", locked_launcher):
            clear_uninstall_status(self.layout, operation_id)

        self.assertTrue(launcher.is_file())
        self.assertTrue(script.is_file())

    @unittest.skipUnless(uninstall_module.os.name == "nt", "the script is for Windows")
    def test_windows_script_removes_the_helper_and_the_folder(self):
        operation_id = "running-helper"
        control = uninstall_module._safe_control_root(self.layout, create=True)
        launcher = uninstall_module._cleanup_launcher_path(self.layout, operation_id)
        launcher.write_bytes(b"helper")
        uninstall_module._write_status(
            uninstall_module.uninstall_status_path(self.layout, operation_id),
            {"status": "succeeded", "operation_id": operation_id},
        )
        payload = mock.Mock(
            cleanup_mode="native_launcher",
            cleanup_executable=str(launcher),
            operation_id=operation_id,
        )

        # An open file cannot be deleted, like the image of a running program.
        with (
            launcher.open("rb"),
            mock.patch.object(uninstall_module.sys, "executable", str(launcher)),
        ):
            self.assertIsNone(uninstall_module._retire_cleanup_runtime(self.layout, payload))
            clear_uninstall_status(self.layout, operation_id)
            self.assertTrue(launcher.is_file())

        deadline = time.monotonic() + 30
        while control.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertFalse(control.exists())

    def test_completed_uninstall_status_prevents_empty_workspace_recreation(self):
        workspace = Path(self.temporary.name) / "completed"
        workspace.mkdir()
        layout = WorkspaceLayout.from_value(workspace)
        control = uninstall_module._safe_control_root(layout, create=True)
        operation_id = "completed-operation"
        uninstall_module._write_status(
            uninstall_module.uninstall_status_path(layout, operation_id),
            {
                "status": "succeeded",
                "operation_id": operation_id,
            },
        )
        start = mock.Mock()
        with (
            mock.patch.object(ManagerClient, "start_daemon", start),
            self.assertRaises(ProductUninstalled) as raised,
        ):
            ManagerClient.ensure_running(workspace, timeout_seconds=0.1)
        self.assertEqual(raised.exception.status["operation_id"], operation_id)
        start.assert_not_called()
        self.assertFalse(layout.root.exists())
        self.assertFalse(control.exists())

    @unittest.skipIf(os.name == "nt", "the menu entry of Linux")
    def test_uninstall_removes_the_menu_entry(self):
        from pandrator_manager.desktop_entry import (
            install_desktop_entry,
            linux_desktop_entry_path,
            linux_icon_path,
        )

        data_home = Path(os.environ["XDG_DATA_HOME"])
        executable = self.layout.bin / "pandrator-manager-launcher"
        install_desktop_entry(self.layout, executable, system="linux")
        entry = linux_desktop_entry_path(environ=os.environ)
        icon = linux_icon_path(environ=os.environ)
        self.assertTrue(entry.is_file())
        self.assertTrue(icon.is_file())
        operation = self._pending_operation(self._plan())
        with mock.patch.object(uninstall_module, "_wait_for_old_manager"):
            result = uninstall_module.run_uninstall_handoff(
                self.layout.workspace,
                operation.id,
            )
        self.assertEqual(result, 0)
        self.assertFalse(entry.exists())
        self.assertFalse(icon.exists())
        self.assertTrue(entry.is_relative_to(data_home.resolve()))

    def test_external_helper_success_preserves_data_and_removes_software(self):
        operation = self._pending_operation(self._plan())
        with mock.patch.object(
            uninstall_module,
            "_wait_for_old_manager",
        ):
            result = uninstall_module.run_uninstall_handoff(
                self.layout.workspace,
                operation.id,
            )
        self.assertEqual(result, 0)
        self.assertFalse((self.layout.root / "app").exists())
        self.assertTrue((self.layout.data / "user.txt").is_file())
        self.assertFalse(self.layout.state.exists())
        status = read_uninstall_status(self.layout, operation.id)
        assert status is not None
        self.assertEqual(status["status"], "succeeded")
        self.assertEqual(status["preserved_data"], str(self.layout.data))
        clear_uninstall_status(self.layout, operation.id)

    def test_no_folder_stays_when_the_outcome_is_read_before_the_helper_ends(self):
        operation = self._pending_operation(self._plan())
        control = uninstall_module.uninstall_control_root(self.layout)
        cleanup = uninstall_module._cleanup_control

        def read_first(layout, operation_id):
            clear_uninstall_status(layout, operation_id)
            self.assertTrue(control.is_dir())
            cleanup(layout, operation_id)

        with (
            mock.patch.object(uninstall_module, "_wait_for_old_manager"),
            mock.patch.object(uninstall_module, "_cleanup_control", side_effect=read_first),
        ):
            result = uninstall_module.run_uninstall_handoff(self.layout.workspace, operation.id)

        self.assertEqual(result, 0)
        self.assertFalse(os.path.lexists(control))

    def test_second_helper_changes_nothing_while_the_first_holds_the_lock(self):
        export = Path(self.temporary.name) / "held-export.zip"
        operation = self._pending_operation(self._plan(purge_data=True, export_data=export))
        lock = uninstall_module._uninstall_lock_path(self.layout, operation.id)
        first = FileLock(lock)
        self.assertTrue(first.acquire())
        try:
            with (
                mock.patch.object(uninstall_module, "_wait_for_old_manager"),
                mock.patch.object(uninstall_module, "_LOCK_SECONDS", 0),
            ):
                second = uninstall_module.run_uninstall_handoff(
                    self.layout.workspace,
                    operation.id,
                )
            self.assertEqual(second, 0)
            self.assertTrue((self.layout.data / "user.txt").is_file())
            self.assertTrue((self.layout.root / "app" / "software.txt").is_file())
            self.assertTrue(export.is_file())
            self.assertFalse(
                uninstall_module.uninstall_status_path(
                    self.layout,
                    operation.id,
                ).exists()
            )
            self.assertEqual(pending_uninstalls(self.layout), (operation.id,))
        finally:
            first.release()
        with mock.patch.object(
            uninstall_module,
            "_wait_for_old_manager",
        ):
            result = uninstall_module.run_uninstall_handoff(
                self.layout.workspace,
                operation.id,
            )
        self.assertEqual(result, 0)
        self.assertFalse(self.layout.data.exists())
        self.assertFalse((self.layout.root / "app").exists())
        self.assertTrue(export.is_file())
        status = read_uninstall_status(self.layout, operation.id)
        assert status is not None
        self.assertEqual(status["status"], "succeeded")
        self.assertFalse(lock.exists())
        clear_uninstall_status(self.layout, operation.id)

    def test_lock_left_by_a_dead_helper_does_not_block_the_uninstall(self):
        operation = self._pending_operation(self._plan())
        lock = uninstall_module._uninstall_lock_path(self.layout, operation.id)
        dead = subprocess.run(
            [
                sys.executable,
                "-c",
                "import os, sys; from pathlib import Path;"
                "from pandrator_manager.file_lock import FileLock;"
                "assert FileLock(Path(sys.argv[1])).acquire(); os._exit(0)",
                str(lock),
            ],
            check=False,
        )
        self.assertEqual(dead.returncode, 0)
        self.assertTrue(lock.exists())
        self.assertFalse(uninstall_module.uninstall_helper_running(self.layout, operation.id))
        with mock.patch.object(
            uninstall_module,
            "_wait_for_old_manager",
        ):
            result = uninstall_module.run_uninstall_handoff(
                self.layout.workspace,
                operation.id,
            )
        self.assertEqual(result, 0)
        self.assertFalse((self.layout.root / "app").exists())
        self.assertFalse(lock.exists())
        clear_uninstall_status(self.layout, operation.id)

    def test_client_waits_for_the_helper_that_holds_the_lock(self):
        operation = self._pending_operation(self._plan(purge_data=True))
        lock = uninstall_module._uninstall_lock_path(self.layout, operation.id)
        status_path = uninstall_module.uninstall_status_path(
            self.layout,
            operation.id,
        )
        held = FileLock(lock)
        polls = 0

        def helper_poll() -> int:
            nonlocal polls
            polls += 1
            if polls == 1:
                # Another helper takes the lock first; the one the client
                # started exits without doing any work.
                assert held.acquire()
            if polls == 3:
                # The working helper writes its status before it lets go.
                uninstall_module._write_status(
                    status_path,
                    {
                        "status": "succeeded",
                        "operation_id": operation.id,
                        "purged_data": True,
                        "preserved_data": None,
                        "export_data": None,
                        "cleanup_residue": None,
                        "message": None,
                        "finished_at": "2026-12-27T10:00:00+00:00",
                    },
                )
                held.release()
            return 0

        helper = mock.Mock()
        helper.poll.side_effect = helper_poll
        start = mock.Mock(return_value=helper)
        with (
            mock.patch.object(ManagerClient, "start_daemon", start),
            self.assertRaises(ProductUninstalled) as raised,
        ):
            ManagerClient._resume_pending_uninstall(
                self.layout,
                timeout_seconds=10,
            )
        start.assert_called_once()
        self.assertEqual(raised.exception.status["status"], "succeeded")
        self.assertFalse(lock.exists())

    def test_handoff_record_keeps_the_fields_of_schema_one(self):
        # The Manager being replaced reads these records with unknown fields
        # refused. A new field needs schema_version 2 and a reader for both.
        operation = self._pending_operation(self._plan())
        raw = json.loads(
            uninstall_module._external_descriptor_path(
                self.layout,
                operation.id,
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(
            set(raw["payload"]),
            {
                "schema_version",
                "operation_id",
                "workspace",
                "expected_revision",
                "purge_data",
                "export_data",
                "targets",
                "prior_services",
                "old_python",
                "old_runtime_mode",
                "old_cwd",
                "old_pid",
                "old_create_time",
                "cleanup_mode",
                "cleanup_executable",
                "cleanup_sha256",
                "autostart_installed",
                "autostart_enabled",
                "status_path",
                "quarantine_path",
                "created_at",
            },
        )
        self.assertEqual(raw["payload"]["schema_version"], 1)
        self.assertEqual(
            set(UninstallHandoffPayload.model_fields),
            set(raw["payload"]),
        )
        UninstallHandoffPayload.model_validate(raw["payload"])

    def test_uninstall_reconciles_embedded_legacy_data_before_removal(self):
        legacy = self.layout.root / "Pandrator"
        output = legacy / "Outputs" / "Legacy Book"
        output.mkdir(parents=True)
        (output / "chapter.wav").write_bytes(b"legacy audio")
        self.application.store.record_owned_path(
            legacy,
            owner_kind="legacy_component",
            owner_id="pandrator",
            evidence={"markers": ["Pandrator/pyproject.toml"]},
        )

        plan = self._plan()
        self.assertIn(
            "uninstall:legacy-data",
            [task.id for task in plan.tasks],
        )
        operation = self._pending_operation(plan)
        self.assertEqual(
            (self.layout.data / "Outputs" / "Legacy Book" / "chapter.wav").read_bytes(),
            b"legacy audio",
        )
        with mock.patch.object(
            uninstall_module,
            "_wait_for_old_manager",
        ):
            result = uninstall_module.run_uninstall_handoff(
                self.layout.workspace,
                operation.id,
            )
        self.assertEqual(result, 0)
        self.assertFalse(legacy.exists())
        self.assertEqual(
            (self.layout.data / "Outputs" / "Legacy Book" / "chapter.wav").read_bytes(),
            b"legacy audio",
        )
        clear_uninstall_status(self.layout, operation.id)

    def _import_legacy_xtts_with_voices(self):
        """Import an old desktop install with a recorded voice and a trained XTTS model."""

        root = self.layout.root
        (root / "config.json").write_text(
            json.dumps({"xtts_support": True}),
            encoding="utf-8",
        )
        xtts = root / "xtts2_api"
        (xtts / "xtts_models" / "MyVoice").mkdir(parents=True)
        (xtts / "xtts_models" / "MyVoice" / "model.pth").write_bytes(b"hours of training")
        stock = xtts / "xtts_models" / "tts_models--multilingual--multi-dataset--xtts_v2"
        stock.mkdir(parents=True)
        (stock / "model.pth").write_bytes(b"stock model")
        (xtts / "run.py").write_text("x", encoding="utf-8")
        (xtts / "pyproject.toml").write_text("x", encoding="utf-8")
        legacy = root / "Pandrator"
        (legacy / "pandrator" / "web").mkdir(parents=True)
        (legacy / "pyproject.toml").write_text("x", encoding="utf-8")
        (legacy / "pandrator" / "web" / "cli.py").write_text("x", encoding="utf-8")
        (legacy / "tts_voices").mkdir()
        (legacy / "tts_voices" / "my_voice.wav").write_bytes(b"recording")
        (legacy / "tts_voices" / "voice_library.json").write_text(
            json.dumps({"voices": ["my_voice"]}),
            encoding="utf-8",
        )
        (legacy / "pandrator_settings.json").write_text("{}", encoding="utf-8")
        report = self.application.legacy_report()
        self.application.import_legacy(
            source_digest=report.source_digest,
            confirmed=True,
        )
        return xtts

    def test_uninstall_keeping_data_keeps_legacy_voices_and_trained_xtts_models(self):
        xtts = self._import_legacy_xtts_with_voices()
        plan = self._plan()
        reconcile = next(task for task in plan.tasks if task.id == "uninstall:legacy-data")
        self.assertGreaterEqual(
            reconcile.estimated_disk_bytes,
            len(b"hours of training") + len(b"recording"),
        )
        operation = self._pending_operation(plan)
        with mock.patch.object(
            uninstall_module,
            "_wait_for_old_manager",
        ):
            result = uninstall_module.run_uninstall_handoff(
                self.layout.workspace,
                operation.id,
            )
        self.assertEqual(result, 0)
        self.assertFalse(xtts.exists())
        self.assertEqual(
            (self.layout.data / "models" / "xtts" / "MyVoice" / "model.pth").read_bytes(),
            b"hours of training",
        )
        self.assertEqual(
            (self.layout.data / "tts_voices" / "my_voice.wav").read_bytes(),
            b"recording",
        )
        self.assertTrue((self.layout.data / "tts_voices" / "voice_library.json").is_file())
        self.assertTrue((self.layout.data / "pandrator_settings.json").is_file())
        self.assertFalse(
            (
                self.layout.data
                / "models"
                / "xtts"
                / "tts_models--multilingual--multi-dataset--xtts_v2"
            ).exists()
        )
        clear_uninstall_status(self.layout, operation.id)

    def _legacy_models(self):
        return next(
            item
            for item in legacy_data_inventory(self.layout).items
            if item.source.name == "xtts_models"
        )

    def test_a_model_trained_further_counts_as_copied_once_both_are_kept(self):
        xtts = self._import_legacy_xtts_with_voices()
        self.assertTrue(legacy_item_copied(self.layout, self._legacy_models()))
        (xtts / "xtts_models" / "MyVoice" / "model.pth").write_bytes(b"trained further")
        self.assertFalse(legacy_item_copied(self.layout, self._legacy_models()))
        reconcile_legacy_data(self.layout)
        self.assertTrue(legacy_item_copied(self.layout, self._legacy_models()))
        kept = self.layout.data / "models" / "xtts" / "MyVoice" / "model.pth"
        self.assertEqual(kept.read_bytes(), b"hours of training")

    @unittest.skipIf(os.name == "nt", "Links need a privilege on Windows")
    def test_a_link_back_to_the_old_model_is_no_copy(self):
        xtts = self._import_legacy_xtts_with_voices()
        copied = self.layout.data / "models" / "xtts" / "MyVoice"
        (copied / "model.pth").unlink()
        copied.rmdir()
        copied.symlink_to(xtts / "xtts_models" / "MyVoice", target_is_directory=True)
        self.assertFalse(legacy_item_copied(self.layout, self._legacy_models()))

    def test_removing_xtts_of_an_import_waits_until_its_models_are_copied(self):
        xtts = self._import_legacy_xtts_with_voices()
        later = xtts / "xtts_models" / "LaterVoice"
        later.mkdir()
        (later / "model.pth").write_bytes(b"trained after the import")

        def remove_xtts() -> OperationState:
            plan = self.application.plan(
                kind=OperationKind.REMOVE,
                desired={"xtts": DesiredComponentState(present=False)},
            )
            operation, created = self.application.submit_operation(
                plan_id=plan.id,
                plan_digest=plan.digest,
                accepted_confirmations=tuple(
                    confirmation.key for confirmation in plan.confirmations
                ),
                idempotency_key=f"remove-xtts-{plan.id}",
            )
            self.assertTrue(created)
            engine = OperationEngine(
                self.application.context,
                self.application.store,
                self.application.registry,
                supervisor=self.supervisor,
            )
            engine._execute(operation.id)
            return self.application.store.get_operation(operation.id).state

        self.assertEqual(remove_xtts(), OperationState.FAILED)
        self.assertEqual(
            (later / "model.pth").read_bytes(),
            b"trained after the import",
        )
        self.assertEqual(
            (self.layout.data / "models" / "xtts" / "LaterVoice" / "model.pth").exists(),
            False,
        )

        reconcile_legacy_data(self.layout)
        self.assertEqual(remove_xtts(), OperationState.SUCCEEDED)
        self.assertFalse(xtts.exists())
        self.assertEqual(
            (self.layout.data / "models" / "xtts" / "LaterVoice" / "model.pth").read_bytes(),
            b"trained after the import",
        )

    def test_imported_legacy_shared_software_is_removed_but_unknown_files_remain(self):
        fish = self.layout.root / "fishs2-cpp-fastapi"
        fish.mkdir()
        (fish / "run.py").write_text("", encoding="utf-8")
        (fish / "pyproject.toml").write_text("", encoding="utf-8")
        pixi_home = self.layout.root / ".pixi-home"
        (pixi_home / "bin").mkdir(parents=True)
        (pixi_home / "bin" / "pixi.exe").write_bytes(b"pixi")
        pixi_cache = self.layout.root / ".pixi-cache"
        pixi_cache.mkdir()
        (pixi_cache / "cache.bin").write_bytes(b"cache")
        config = self.layout.root / "config.json"
        config.write_text(
            json.dumps({"fishs2_support": False}),
            encoding="utf-8",
        )
        (self.layout.root / "packaging_layout.json").write_text(
            json.dumps(
                {
                    "layout_version": 1,
                    "shared_paths": [
                        ".pixi-home",
                        ".pixi-cache",
                        "config.json",
                        "packaging_layout.json",
                    ],
                    "component_paths": {
                        "fishs2": ["fishs2-cpp-fastapi"],
                    },
                }
            ),
            encoding="utf-8",
        )
        unknown = self.layout.root / "personal-notes.txt"
        unknown.write_text("keep", encoding="utf-8")
        report = self.application.legacy_report()
        assert report is not None
        self.application.import_legacy(
            source_digest=report.source_digest,
            confirmed=True,
        )

        operation = self._pending_operation(self._plan())
        self.assertTrue((self.layout.data / "config.json").is_file())
        with mock.patch.object(
            uninstall_module,
            "_wait_for_old_manager",
        ):
            result = uninstall_module.run_uninstall_handoff(
                self.layout.workspace,
                operation.id,
            )

        self.assertEqual(result, 0)
        self.assertFalse(fish.exists())
        self.assertFalse(pixi_home.exists())
        self.assertFalse(pixi_cache.exists())
        self.assertFalse(config.exists())
        self.assertTrue(unknown.is_file())
        self.assertTrue((self.layout.data / "config.json").is_file())
        clear_uninstall_status(self.layout, operation.id)

    def test_purge_can_export_data_before_removal(self):
        export = Path(self.temporary.name) / "data-export.zip"
        operation = self._pending_operation(
            self._plan(
                purge_data=True,
                export_data=export,
            )
        )
        with zipfile.ZipFile(export) as archive:
            self.assertEqual(
                archive.read("data/user.txt").decode(),
                "preserve me",
            )
            self.assertIsNone(archive.testzip())
        with mock.patch.object(
            uninstall_module,
            "_wait_for_old_manager",
        ):
            result = uninstall_module.run_uninstall_handoff(
                self.layout.workspace,
                operation.id,
            )
        self.assertEqual(result, 0)
        self.assertFalse(self.layout.data.exists())
        self.assertTrue(export.is_file())
        clear_uninstall_status(self.layout, operation.id)

    def test_a_login_entry_that_could_not_be_removed_is_tried_again(self):
        operation = self._pending_operation(self._plan())
        configure_tray = self.tray_configurator
        registration = configure_tray(self.layout, enabled=True)
        assert isinstance(registration, Path)
        self.assertTrue(registration.is_file())
        data_before = (self.layout.data / "user.txt").read_bytes()
        attempts = 0

        def fail_once(
            layout: WorkspaceLayout,
            *,
            enabled: bool,
        ) -> Path | str:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("fixture tray registration is busy")
            return configure_tray(layout, enabled=enabled)

        with (
            mock.patch.object(
                uninstall_module,
                "_wait_for_old_manager",
            ),
            mock.patch.object(
                uninstall_module,
                "configure_tray_autostart",
                side_effect=fail_once,
            ),
        ):
            finished = uninstall_module.run_uninstall_handoff(
                self.layout.workspace,
                operation.id,
            )

        # The rest is gone, and nobody has to keep it for the sake of one entry.
        self.assertEqual(finished, 0)
        self.assertEqual(attempts, 1)
        self.assertTrue(registration.is_file())
        self.assertEqual(pending_uninstalls(self.layout), ())
        self.assertFalse(self.layout.database.exists())
        status = read_uninstall_status(self.layout, operation.id)
        assert status is not None
        self.assertEqual(status["status"], "succeeded_with_cleanup_residue")
        self.assertTrue(status["integrations_left"])
        self.assertIsNone(status["cleanup_residue"])
        self.assertEqual(
            (self.layout.data / "user.txt").read_bytes(),
            data_before,
        )

        with (
            mock.patch.object(
                uninstall_module,
                "_wait_for_old_manager",
            ),
            mock.patch.object(
                uninstall_module,
                "configure_tray_autostart",
                side_effect=fail_once,
            ),
        ):
            completed = clear_uninstall_status(self.layout, operation.id)

        self.assertEqual(attempts, 2)
        self.assertFalse(registration.exists())
        self.assertIsNone(read_uninstall_status(self.layout, operation.id))
        assert completed is not None
        self.assertEqual(completed["status"], "succeeded")
        self.assertEqual(
            (self.layout.data / "user.txt").read_bytes(),
            data_before,
        )
        clear_uninstall_status(self.layout, operation.id)

    def test_precommit_failure_restores_files_state_and_service_desires(self):
        export = Path(self.temporary.name) / "rollback-export.zip"
        operation = self._pending_operation(self._plan(export_data=export))
        configure_tray = self.tray_configurator
        registration = configure_tray(self.layout, enabled=True)
        assert isinstance(registration, Path)
        self.assertTrue(registration.is_file())
        restart = mock.Mock()
        with (
            mock.patch.object(
                uninstall_module,
                "_wait_for_old_manager",
            ),
            mock.patch.object(
                uninstall_module,
                "_write_authenticated",
                side_effect=RuntimeError("commit failed"),
            ),
            mock.patch.object(
                uninstall_module,
                "_restart_previous_manager",
                restart,
            ),
            mock.patch.object(
                uninstall_module,
                "configure_tray_autostart",
                side_effect=configure_tray,
            ),
        ):
            result = uninstall_module.run_uninstall_handoff(
                self.layout.workspace,
                operation.id,
            )
        self.assertEqual(result, 2)
        self.assertTrue(registration.is_file())
        self.assertTrue((self.layout.root / "app" / "software.txt").is_file())
        self.assertTrue((self.layout.data / "user.txt").is_file())
        self.assertTrue(self.layout.database.is_file())
        self.assertTrue(export.is_file())
        failure = read_uninstall_status(self.layout, operation.id)
        assert failure is not None
        self.assertEqual(failure["status"], "failed")
        self.assertIn(str(export.resolve()), failure["error"])
        failed = self.application.store.get_operation(operation.id)
        self.assertEqual(failed.state, OperationState.FAILED)
        self.assertIn(str(export.resolve()), failed.error_message or "")
        again = self.application.retry_plan(failed.id)
        self.assertEqual(
            again.impacts["uninstall"]["export_data"],
            str(export.resolve().with_name("rollback-export-2.zip")),
        )
        restored_service = {
            service.id: service for service in self.application.store.list_services()
        }["fixture.service"]
        self.assertTrue(restored_service.desired_running)
        restart.assert_called_once()

    def test_a_folder_that_cannot_be_moved_brings_the_others_back(self):
        operation = self._pending_operation(self._plan())
        envelope, _descriptor = read_uninstall_handoff(self.layout, operation.id)
        targets = [Path(target) for target in envelope.payload.targets]
        present = [target for target in targets if target.exists()]
        self.assertGreater(len(present), 1)
        refused: list[Path] = []
        move = os.replace

        def refuse_the_last(source, destination):
            if Path(source) == present[-1]:
                refused.append(Path(source))
                raise PermissionError(13, "Access is denied", str(source))
            move(source, destination)

        restart = mock.Mock()
        with (
            mock.patch.object(uninstall_module, "_wait_for_old_manager"),
            mock.patch.object(uninstall_module, "_restart_previous_manager", restart),
            mock.patch.object(uninstall_module.time, "sleep"),
            mock.patch.object(uninstall_module.os, "replace", side_effect=refuse_the_last),
        ):
            result = uninstall_module.run_uninstall_handoff(self.layout.workspace, operation.id)

        self.assertTrue(refused)
        self.assertEqual(2, result)
        self.assertEqual(present, [target for target in targets if target.exists()])
        self.assertTrue((self.layout.root / "app" / "software.txt").is_file())
        restart.assert_called_once()
        failure = self.application.store.get_operation(operation.id).recovery["failure"]
        self.assertTrue(failure["retry"])
        self.assertIn("Another program is using a file", failure["explanation"])

    def test_a_folder_in_use_for_a_moment_is_moved_all_the_same(self):
        folder = Path(self.temporary.name)
        (folder / "engine").mkdir()
        move, attempts = os.replace, []

        def busy_twice(source, destination):
            attempts.append(source)
            if len(attempts) < 3:
                raise PermissionError(13, "Access is denied", str(source))
            move(source, destination)

        with (
            mock.patch.object(control_files_module, "held_by_another_program", return_value=True),
            mock.patch.object(uninstall_module.time, "sleep"),
            mock.patch.object(uninstall_module.os, "replace", side_effect=busy_twice),
        ):
            uninstall_module._move(folder / "engine", folder / "moved")

        self.assertEqual(3, len(attempts))
        self.assertTrue((folder / "moved").is_dir())


if __name__ == "__main__":
    unittest.main()
