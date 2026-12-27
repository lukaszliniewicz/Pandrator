"""A first installation keeps Pandrator when an optional extra fails."""

import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from dulwich import porcelain

from pandrator_manager.application import create_application
from pandrator_manager.components import ComponentRegistry
from pandrator_manager.components.builtin import MarkerComponentDriver
from pandrator_manager.components.slots import active_component_path
from pandrator_manager.errors import CancellationRequested
from pandrator_manager.models import (
    ComponentDefinition,
    DesiredComponentState,
    OperationKind,
    OperationState,
    TaskState,
)
from pandrator_manager.operations import OperationEngine


class _ManagerStopped(BaseException):
    """The Manager ends here, as when the computer is switched off."""


class FirstInstallExtrasTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        repository = self.base / "origin"
        porcelain.init(str(repository))
        (repository / "marker.txt").write_text("one", encoding="utf-8")
        porcelain.add(str(repository), paths=["marker.txt"])
        porcelain.commit(
            str(repository),
            message=b"one",
            author=b"Pandrator tests <tests@example.invalid>",
            committer=b"Pandrator tests <tests@example.invalid>",
        )
        # Pandrator installs only from a release tag.
        porcelain.tag_create(str(repository), b"v.0.1.0")
        # The order puts an extra on either side of Pandrator.
        dependencies = {
            "engine": (),
            "pandrator": ("needed",),
            "engine_training": ("engine",),
            "other": (),
            "needed": (),
        }
        self.registry = ComponentRegistry(
            tuple(
                ComponentDefinition(
                    id=component_id,
                    label=component_id.title(),
                    driver="marker",
                    source_markers=("marker.txt",),
                    owned_paths=(f"services/{component_id}",),
                    resource_locks=(f"component:{component_id}",),
                    repo_url=str(repository),
                    dependencies=requires,
                )
                for component_id, requires in dependencies.items()
            ),
            (MarkerComponentDriver(),),
        )
        self.open()

    def open(self):
        self.application = create_application(
            self.base / "workspace", registry=self.registry
        )
        self.store = self.application.store

    def submit(self, *component_ids):
        plan = self.application.plan(
            kind=OperationKind.INSTALL,
            desired={item: DesiredComponentState() for item in component_ids},
        )
        operation, _created = self.application.submit_operation(
            plan_id=plan.id,
            plan_digest=plan.digest,
            accepted_confirmations=tuple(item.key for item in plan.confirmations),
            idempotency_key=str(uuid.uuid4()),
        )
        return operation.id

    def run_operation(self, operation_id, fails=(), error=RuntimeError):
        def reject(_operation, task, _result):
            if task.kind == "activate_component" and task.component_id in fails:
                raise error("nmake was not found")

        OperationEngine(
            self.application.context,
            self.store,
            self.registry,
            fault_injector=reject,
        )._execute(operation_id)
        return self.store.get_operation(operation_id)

    def installed(self):
        return {
            component_id
            for component_id in ("engine", "pandrator", "engine_training", "other", "needed")
            if active_component_path(self.application.context.layout, component_id)
        }

    def test_pandrator_and_the_other_extras_stay(self):
        operation_id = self.submit("engine", "engine_training", "pandrator", "needed", "other")
        operation = self.run_operation(operation_id, fails={"engine"})

        self.assertEqual(OperationState.SUCCEEDED, operation.state)
        self.assertEqual(1.0, operation.progress)
        self.assertEqual({"pandrator", "needed", "other"}, self.installed())
        # What needs the engine goes with it, and both say why.
        self.assertEqual(
            {"engine", "engine_training"}, set(operation.recovery["left_out"])
        )
        self.assertIn(
            "nmake", operation.recovery["left_out"]["engine"]["message"]
        )
        self.assertEqual(
            {"pandrator", "needed", "other"},
            {item["owner_id"] for item in self.store.owned_paths()},
        )
        states = {
            item.task.component_id: item.state
            for item in self.store.operation_tasks(operation_id)
            if item.task.kind == "stage_component"
        }
        self.assertEqual(TaskState.ROLLED_BACK, states["engine"])
        self.assertEqual(TaskState.SKIPPED, states["engine_training"])

        # It can be installed later, on its own.
        again = self.run_operation(self.submit("engine"))
        self.assertEqual(OperationState.SUCCEEDED, again.state)
        self.assertIn("engine", self.installed())

    def test_a_failure_of_pandrator_or_what_it_needs_undoes_everything(self):
        for failing in ("pandrator", "needed"):
            with self.subTest(failing=failing):
                operation = self.run_operation(
                    self.submit("pandrator", "needed", "other"), fails={failing}
                )
                self.assertEqual(OperationState.FAILED, operation.state)
                self.assertEqual(set(), self.installed())

    def test_an_extra_added_later_is_undone_whole(self):
        self.run_operation(self.submit("pandrator", "needed"))
        operation = self.run_operation(
            self.submit("engine", "other"), fails={"engine"}
        )
        self.assertEqual(OperationState.FAILED, operation.state)
        self.assertEqual({"pandrator", "needed"}, self.installed())

    def test_cancelling_still_undoes_everything(self):
        operation = self.run_operation(
            self.submit("engine", "pandrator", "needed"),
            fails={"engine"},
            error=lambda _message: CancellationRequested(),
        )
        self.assertEqual(OperationState.CANCELLED, operation.state)
        self.assertEqual(set(), self.installed())

    def test_a_restart_in_the_middle_of_undoing_goes_on(self):
        operation_id = self.submit("engine", "pandrator", "needed", "other")
        update = self.store.update_operation_task

        def stop_after_the_first_undo(operation, task_id, **values):
            update(operation, task_id, **values)
            if values["state"] == TaskState.ROLLED_BACK:
                raise _ManagerStopped

        with (
            mock.patch.object(
                self.store, "update_operation_task", stop_after_the_first_undo
            ),
            self.assertRaises(_ManagerStopped),
        ):
            self.run_operation(operation_id, fails={"engine"})
        self.open()
        engine = OperationEngine(
            self.application.context, self.store, self.registry
        )
        engine._recover_interrupted()
        engine._execute(operation_id)

        operation = self.store.get_operation(operation_id)
        self.assertEqual(OperationState.SUCCEEDED, operation.state)
        self.assertEqual({"engine"}, set(operation.recovery["left_out"]))
        self.assertEqual({"pandrator", "needed", "other"}, self.installed())

    def test_a_restart_undoes_an_extra_whose_tasks_had_all_succeeded(self):
        operation_id = self.submit("engine", "pandrator", "needed")
        with (
            mock.patch.object(
                OperationEngine, "_undo_left_out", side_effect=_ManagerStopped
            ),
            self.assertRaises(_ManagerStopped),
        ):
            self.run_operation(operation_id, fails={"engine"})
        for record in self.store.operation_tasks(operation_id):
            if record.task.component_id == "engine":
                self.store.update_operation_task(
                    operation_id,
                    record.task.id,
                    state=TaskState.SUCCEEDED,
                    attempt=record.attempt,
                    result=record.result,
                )
        self.open()
        engine = OperationEngine(self.application.context, self.store, self.registry)
        engine._recover_interrupted()
        engine._execute(operation_id)

        self.assertEqual({"pandrator", "needed"}, self.installed())
        states = {
            record.state
            for record in self.store.operation_tasks(operation_id)
            if record.task.component_id == "engine"
        }
        self.assertNotIn(TaskState.SUCCEEDED, states)


if __name__ == "__main__":
    unittest.main()
