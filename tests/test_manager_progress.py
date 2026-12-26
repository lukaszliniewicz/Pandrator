"""A running task reports how far it is and what it is doing."""

import sys
from types import SimpleNamespace

from pandrator_manager.application import create_application
from pandrator_manager.models import (
    OperationKind,
    OperationRecord,
    OperationState,
    OperationTaskRecord,
    TaskSpec,
    utc_now,
)
from pandrator_manager.operations.engine import OperationEngine, _TaskProgress
from pandrator_manager.processes import CommandRunner, CommandSpec


def _record(task_id, weight):
    return OperationTaskRecord(
        operation_id="op",
        task=TaskSpec(
            id=task_id,
            kind="stage_audio_cpp",
            label=task_id,
            component_id="audio_cpp",
            estimated_download_bytes=weight,
        ),
        ordinal=0,
    )


def _engine(stored):
    return SimpleNamespace(
        _left_out=OperationEngine._left_out,
        _now=utc_now,
        store=SimpleNamespace(update_operation=lambda record: stored.append(record.model_copy())),
    )


def _operation():
    return OperationRecord(
        id="op", plan_id="plan", kind=OperationKind.INSTALL, state=OperationState.RUNNING
    )


def test_task_fraction_moves_the_operation_forward_only_and_is_throttled():
    stored = []
    operation = _operation()
    report = _TaskProgress(_engine(stored), operation, [_record("a", 1000)], "a")

    report(0.5, "Downloading model 3 of 21")
    assert operation.progress == 0.5
    assert stored[-1].detail == "Downloading model 3 of 21"
    count = len(stored)
    report(0.501, "Downloading model 3 of 21")
    assert len(stored) == count
    report(0.2, None)
    assert operation.progress == 0.501
    report(0.6, "Downloading model 4 of 21")
    assert stored[-1].progress == 0.6


def test_a_new_phase_is_stored_at_once():
    stored = []
    report = _TaskProgress(_engine(stored), _operation(), [_record("a", 1000)], "a")
    report(0.5, "Downloading the speech program, file 1 of 2: 1.2 GB of 1.3 GB")
    report(0.501, "Downloading the speech program, file 1 of 2: 1.3 GB of 1.3 GB")
    assert len(stored) == 1
    report(0.501, "Unpacking the speech program")
    assert [record.detail for record in stored[1:]] == ["Unpacking the speech program"]


def test_the_detail_travels_where_an_older_manager_can_read_it():
    operation = _operation()
    assert "detail" not in operation.model_dump_json()
    operation.detail = "Unpacking"
    stored = operation.model_dump(mode="json")
    assert "detail" not in stored
    assert stored["recovery"]["detail"] == "Unpacking"
    assert OperationRecord.model_validate_json(operation.model_dump_json()) == operation


def test_the_engine_stores_reports_while_a_task_runs(tmp_path):
    application = create_application(tmp_path / "workspace")
    seen = []

    class Handler:
        def execute(self, execution, task):
            execution.report_progress(0.5, "Half way")
            seen.append(application.store.get_operation(execution.operation.id))
            return {}

    engine = OperationEngine(
        application.context, application.store, application.registry, task_handler=Handler()
    )
    operation = _operation()
    record = _record("a", 10)
    updates = []
    engine.store = SimpleNamespace(
        update_operation=lambda item: updates.append(item.model_copy()),
        update_operation_task=lambda *a, **k: None,
        operation_tasks=lambda _id: [record],
        get_operation=lambda _id: updates[-1],
    )
    engine._event = lambda *a, **k: None
    application.store.get_operation = lambda _id: updates[-1]
    engine._run_task(SimpleNamespace(operation=operation, report_progress=None), record)

    assert seen[0].progress == 0.5
    assert seen[0].detail == "Half way"
    assert operation.detail is None


def test_the_runner_looks_in_while_a_command_runs():
    ticks = []
    runner = CommandRunner(on_tick=lambda: ticks.append(1), tick_seconds=0.1)
    runner.run(CommandSpec(argv=(sys.executable, "-c", "import time; time.sleep(0.8)")))
    assert len(ticks) >= 2
