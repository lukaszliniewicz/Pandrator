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
    runner = CommandRunner(on_tick=lambda _process: ticks.append(1), tick_seconds=0.1)
    runner.run(CommandSpec(argv=(sys.executable, "-c", "import time; time.sleep(0.8)")))
    assert len(ticks) >= 2


def test_a_stalled_download_says_nothing_received_and_returns_with_bytes():
    import threading

    stored = []
    changed = threading.Event()

    def save(record):
        stored.append(record.model_copy())
        if record.detail == "Nothing received for 20 seconds. Trying again.":
            changed.set()

    engine = _engine([])
    engine.store = SimpleNamespace(update_operation=save)
    operation = _operation()
    report = _TaskProgress(
        engine,
        operation,
        [_record("a", 1000)],
        "a",
        stall_seconds=0.2,
    )
    try:
        report(0.1, "Downloading model 1 of 2")
        assert changed.wait(timeout=30)
        assert operation.detail == "Nothing received for 20 seconds. Trying again."
        report(0.2, "Downloading model 1 of 2")
        assert operation.detail == "Downloading model 1 of 2"
        assert stored[-1].detail == "Downloading model 1 of 2"
        assert operation.progress == 0.2
    finally:
        report.close()


def test_a_stall_through_the_engine_reaches_the_stored_operation(tmp_path):
    import threading
    import time

    application = create_application(tmp_path / "workspace")
    stalled = threading.Event()

    class Handler:
        def execute(self, execution, task):
            execution.report_progress(0.1, "Downloading a file")
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if (
                    execution.operation.detail
                    == "Nothing received for 20 seconds. Trying again."
                ):
                    stalled.set()
                    break
                time.sleep(0.02)
            execution.report_progress(0.2, "Downloading the next file")
            return {}

    from pandrator_manager.operations import engine as engine_module

    original = engine_module.PROGRESS_STALL_SECONDS
    engine_module.PROGRESS_STALL_SECONDS = 0.2
    try:
        engine = OperationEngine(
            application.context,
            application.store,
            application.registry,
            task_handler=Handler(),
        )
        operation = _operation()
        record = _record("a", 10)
        record.task = record.task.model_copy(
            update={"kind": "stage_component", "component_id": "audio_cpp"}
        )
        updates = []
        engine.store = SimpleNamespace(
            update_operation=lambda item: updates.append(item.model_copy()),
            update_operation_task=lambda *a, **k: None,
            operation_tasks=lambda _id: [record],
            get_operation=lambda _id: operation,
        )
        engine._event = lambda *a, **k: None
        execution = SimpleNamespace(operation=operation, report_progress=None)
        engine._run_task(execution, record)
        assert stalled.is_set()
        assert operation.detail is None
        assert any(
            item.detail == "Nothing received for 20 seconds. Trying again."
            for item in updates
        )
        assert updates[-1].detail == "Downloading the next file" or updates[-1].detail is None
    finally:
        engine_module.PROGRESS_STALL_SECONDS = original


def test_weights_count_pandrator_packages_where_they_are_fetched():
    from pandrator_manager.models import TaskSpec
    from pandrator_manager.operations.engine import _task_weights

    def task(task_id, kind, component_id, size=0, inputs=None):
        return TaskSpec(
            id=task_id,
            kind=kind,
            label=task_id,
            component_id=component_id,
            estimated_download_bytes=size,
            inputs=inputs or {},
        )

    weights = _task_weights(
        [
            task("pandrator:stage", "stage_component", "pandrator", 1000),
            task("pandrator:start", "start_application", "pandrator"),
            task(
                "audio_cpp:stage",
                "stage_audio_cpp",
                "audio_cpp",
                500,
                {"model_changes": {"add": ["m"], "remove": [], "retain": []}},
            ),
        ]
    )
    assert weights["pandrator:stage"] == 100
    assert weights["audio_cpp:stage"] == 1400
    assert weights["pandrator:start"] == 1

    without_models = _task_weights(
        [
            task("pandrator:stage", "stage_component", "pandrator", 1000),
            task("pandrator:start", "start_application", "pandrator"),
            task(
                "audio_cpp:stage",
                "stage_audio_cpp",
                "audio_cpp",
                500,
                {"model_changes": {"add": [], "remove": [], "retain": ["m"]}},
            ),
        ]
    )
    assert without_models["audio_cpp:stage"] == 500
    assert without_models["pandrator:start"] == 901


def test_an_unresolvable_package_is_not_called_a_lost_connection(tmp_path):
    import subprocess

    from pandrator_manager.failures import explain

    solver = subprocess.CalledProcessError(
        1,
        ["pixi", "install"],
        stderr="error: failed to resolve pypi dependencies\n",
    )
    assert explain(solver, folder=tmp_path) is None
    resolver = subprocess.CalledProcessError(
        1,
        ["pixi", "install"],
        stderr="error: failed to resolve 'pypi.org'\n",
    )
    failure = explain(resolver, folder=tmp_path)
    assert failure is not None
    assert "no connection" in failure.explanation
