"""Single-writer durable task journal with cancellation and rollback."""

from __future__ import annotations

import contextlib
import logging
import queue
import sqlite3
import threading
import time
from _thread import RLock as RLockType
from collections.abc import Callable, Collection, Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..application_work import ApplicationWork, saved_secret
from ..components import ComponentRegistry
from ..context import DirectStartSignal, ManagerContext
from ..errors import CancellationRequested, ManagerError
from ..failures import explain
from ..model_maintenance import (
    FINISH_UNDO,
    can_undo,
    ensure_application_quiescent_for_model_maintenance,
    has_begun,
    plan_touches_audio_cpp,
    waiting_for,
    work_in_the_way,
)
from ..models import (
    PREPARING_KINDS,
    TERMINAL_OPERATION_STATES,
    ComponentState,
    OperationRecord,
    OperationState,
    OperationTaskRecord,
    TaskSpec,
    TaskState,
)
from ..release_tags import is_newer
from ..releases.authority import ReleaseAuthority
from ..runtime_specs import PANDRATOR_WORKER_SERVICES
from ..state import ManagerStore
from ..supervisor import ProcessSupervisor
from ..updates import installed_pandrator
from .contracts import OperationTaskContext
from .handlers import FilesystemTaskHandler
from .service_tasks import service_stop_journal

PRODUCT_COMPONENT = "pandrator"
# A running task's reports are stored at most this often, or per full percent.
PROGRESS_INTERVAL_SECONDS = 2.0
# How long a download may receive nothing before the operation says so.
PROGRESS_STALL_SECONDS = 20.0
PROGRESS_STALL_TEXT = "Nothing received for 20 seconds. Trying again."
# How often an operation looks whether the work it waits for has finished.
WORK_LOOK_SECONDS = 3.0
# An operation whose state could not be stored is tried again after this, then after
# twice as long each time. The disk may be full, and has room again later.
FIRST_RETRY_SECONDS = 10.0
LONGEST_RETRY_SECONDS = 300.0
# Up to the version before this one, Pandrator takes no new job while an operation
# of audio.cpp is under way, whatever that operation is doing.
WORKS_BESIDE_DOWNLOADS_SINCE = "0.23.4"
# Tasks that wait on a download, where silence means a quiet network.
_STALL_WATCHED_KINDS = frozenset(
    {
        "stage_component",
        "stage_crispasr",
        "stage_audio_cpp",
        "stage_text_recognition",
        "download_release",
        "ensure_runtime_tool",
        "download_sentence_model",
    }
)


# What is not as it was before, when undoing one of these tasks fails.
_NOT_UNDONE = {
    "activate_component": "{label} could not go back to the version before",
    "ensure_runtime_tool": "Pixi, which installs the programs, could not go back to the version before",
    "finalize": "Pandrator could not be started again as it was before",
    "remove_owned_component": "The files of {label} could not be put back",
    "start_application": "Pandrator could not go back to how it ran before",
    "stop_service": "{label} could not be started again",
    "validate_service": "The new version of {label} could not be stopped",
    "verify_component": "The new version of {label} could not be removed",
}


class _ManagerStops(Exception):
    """The Manager ends while an operation waits; its next start goes on with it."""


class _Lifecycle:
    """The lock of whatever starts or stops programs, for one operation.

    The operation takes it with its first change and keeps it to the end.
    """

    def __init__(self, lock: RLockType) -> None:
        self._lock = lock
        self.held = False

    def take(self, unless: Callable[[], None] | None = None) -> None:
        while not self.held:
            # Somebody may be starting a service, which can take minutes.
            self.held = self._lock.acquire(timeout=0.5)
            if not self.held and unless is not None:
                unless()

    def release(self) -> None:
        if self.held:
            self.held = False
            self._lock.release()


class _TaskProgress:
    """Turn a task's own fraction into the operation's progress and store it."""

    def __init__(
        self,
        engine: "OperationEngine",
        operation: OperationRecord,
        records: list[OperationTaskRecord],
        task_id: str,
        *,
        stall_seconds: float | None = None,
    ) -> None:
        self.engine = engine
        self.operation = operation
        weights = _task_weights(record.task for record in records)
        total = sum(weights.values()) or 1
        left_out = engine._left_out(operation)
        done = sum(
            weights[record.task.id]
            for record in records
            if record.task.id != task_id
            and (record.state == TaskState.SUCCEEDED or record.task.component_id in left_out)
        )
        self.base = done / total
        self.share = weights.get(task_id, 1) / total
        self.stored_at = 0.0
        self.stored_percent = int(operation.progress * 100)
        self.stored_phase = ""
        self._lock = threading.RLock()
        self._stall_seconds = stall_seconds
        self._last_activity = time.monotonic()
        self._last_fraction: float | None = None
        self._last_detail: str | None = None
        self._last_normal_detail: str | None = None
        self._stalled = False
        self._closed = threading.Event()
        self._watchdog: threading.Thread | None = None
        if stall_seconds is not None and stall_seconds > 0:
            self._watchdog = threading.Thread(
                target=self._watch,
                name="pandrator-task-progress-stall",
                daemon=True,
            )
            self._watchdog.start()

    def _watch(self) -> None:
        assert self._stall_seconds is not None
        interval = min(0.5, max(0.02, self._stall_seconds / 10))
        while not self._closed.wait(interval):
            with self._lock:
                if self._closed.is_set() or self._stalled:
                    continue
                if time.monotonic() - self._last_activity < self._stall_seconds:
                    continue
                self._last_normal_detail = self.operation.detail
                self.operation.detail = PROGRESS_STALL_TEXT
                self._stalled = True
                self._store(force=True)

    def _store(self, *, force: bool = False) -> None:
        operation = self.operation
        now = time.monotonic()
        percent = int(operation.progress * 100)
        # What is being done stands before the colon, how far it is after it.
        # A new phase may last minutes without another report.
        phase = (operation.detail or "").partition(":")[0]
        if (
            not force
            and now - self.stored_at < PROGRESS_INTERVAL_SECONDS
            and percent == self.stored_percent
            and phase == self.stored_phase
        ):
            return
        operation.updated_at = self.engine._now()
        try:
            self.engine.store.update_operation(operation)
        except sqlite3.OperationalError:
            # Showing progress is never worth failing a download for.
            logging.warning("Could not store progress for %s", operation.id)
            return
        self.stored_at = now
        self.stored_percent = percent
        self.stored_phase = phase

    def __call__(self, fraction: float | None, detail: str | None) -> None:
        with self._lock:
            operation = self.operation
            bounded_detail = detail[:300] if detail else None
            activity = (
                fraction is not None
                and (self._last_fraction is None or fraction > self._last_fraction)
            ) or bounded_detail != self._last_detail
            if fraction is not None:
                self._last_fraction = max(
                    self._last_fraction if self._last_fraction is not None else 0.0,
                    fraction,
                )
                reached = self.base + self.share * min(max(fraction, 0.0), 1.0)
                operation.progress = max(operation.progress, min(reached, 1.0))
            self._last_detail = bounded_detail
            if activity:
                self._last_activity = time.monotonic()
            was_stalled = self._stalled
            self._stalled = False
            operation.detail = bounded_detail
            self._store(force=was_stalled)

    def close(self) -> None:
        self._closed.set()
        if self._watchdog is not None and self._watchdog.is_alive():
            self._watchdog.join(timeout=1)


def _task_weights(tasks: Iterable[TaskSpec]) -> dict[str, int]:
    """How much of an operation each task is, by the bytes it brings.

    Pandrator and the engines with a Python of their own bring most of theirs
    when they first start. The estimate is with the task that fetches their
    source, which takes seconds, and the bar stood at its end from then on.
    When a speech model is installed, though, the engine's model download uses
    Pandrator's Python first, so those bytes count there.
    """

    tasks = tuple(tasks)
    weights: dict[str, int] = {}
    for task in tasks:
        weight = max(
            1,
            task.estimated_download_bytes + task.estimated_disk_bytes,
        )
        declared = task.inputs.get("weight")
        if type(declared) is int and declared > 0:
            weight = max(weight, declared)
        weights[task.id] = weight
    starts = {
        task.component_id: task.id
        for task in tasks
        if task.kind in {"validate_service", "start_application"}
    }
    # The environment of a new version is made before the present one stops.
    prepared = {
        task.component_id: task.id for task in tasks if task.inputs.get("prepare_environment")
    }
    python_fetch = next(
        (
            task.id
            for task in tasks
            if task.kind == "stage_audio_cpp"
            and (
                (
                    isinstance(task.inputs.get("model_changes"), dict)
                    and bool(task.inputs["model_changes"].get("add"))
                )
                or bool(task.inputs.get("model_refreshes"))
            )
        ),
        None,
    )
    for task in tasks:
        target = prepared.get(task.component_id) or starts.get(task.component_id)
        if task.kind == "stage_component" and target is not None:
            later = weights[task.id] * 9 // 10
            weights[task.id] -= later
            if (
                task.component_id == "pandrator"
                and python_fetch is not None
                and not prepared.get(task.component_id)
            ):
                target = python_fetch
            weights[target] += later
    return weights


class _StoreCancellation:
    def __init__(self, store: ManagerStore, operation_id: str) -> None:
        self.store = store
        self.operation_id = operation_id

    @property
    def requested(self) -> bool:
        try:
            return self.store.cancellation_requested(self.operation_id)
        except sqlite3.OperationalError as error:
            if "locked" not in str(error).casefold():
                raise
            # Cancellation is polled repeatedly while the child process runs.
            # A transient busy database must not turn into task failure; the
            # next poll will observe the durable flag after the writer commits.
            logging.warning(
                "Manager database was busy while polling cancellation for %s; "
                "the operation remains active and will retry.",
                self.operation_id,
            )
            return False

    def raise_if_requested(self) -> None:
        if self.requested:
            raise CancellationRequested()


class OperationEngine:
    def __init__(
        self,
        context: ManagerContext,
        store: ManagerStore,
        registry: ComponentRegistry,
        *,
        supervisor: ProcessSupervisor | None = None,
        task_handler: FilesystemTaskHandler | None = None,
        service_spec_factory=None,
        release_authority: ReleaseAuthority | None = None,
        lifecycle_lock: RLockType | None = None,
        manager_handoff_callback: (Callable[[OperationTaskContext, dict], None] | None) = None,
        fault_injector=None,
    ) -> None:
        self.context = context
        self.store = store
        self.registry = registry
        self.supervisor = supervisor
        self.task_handler = task_handler or FilesystemTaskHandler()
        self.service_spec_factory = service_spec_factory
        self.release_authority = release_authority
        # The daemon passes ManagerApplication's lock here so durable
        # maintenance cannot interleave with direct runtime mutations.  A
        # private default keeps standalone/test callers backwards compatible.
        self.lifecycle_lock = lifecycle_lock if lifecycle_lock is not None else threading.RLock()
        self.manager_handoff_callback = manager_handoff_callback
        self.fault_injector = fault_injector
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._queued: set[str] = set()
        self._queued_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        # The pause before the next attempt at an operation, and when it is over.
        self._retries: dict[str, tuple[float, float]] = {}

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        stored = True
        try:
            self._recover_interrupted()
            self._offer_to_finish_undoing()
        except sqlite3.Error:
            stored = False
            logging.exception("Could not store which operations were interrupted")
        self._thread = threading.Thread(
            target=self._worker,
            name="pandrator-manager-operations",
            daemon=True,
        )
        self._thread.start()
        for operation in self.store.list_operations(active_only=True, limit=500):
            if operation.state == OperationState.HANDOFF_PENDING:
                continue
            if stored:
                self.enqueue(operation.id)
            else:
                self._try_later(operation.id)

    def shutdown(self, *, timeout: float | None = 5) -> bool:
        """Request a stop and report whether this worker has finished.

        The active operation retains its cancellation/rollback behavior. A
        bounded wait can return False while it finishes; resource owners must
        wait for completion before retiring resources. A worker callback may
        request its own stop, but cannot wait for itself.
        """
        self._stop_event.set()
        self._queue.put(None)
        thread = self._thread
        if thread is None:
            return True
        if thread is threading.current_thread():
            return False
        thread.join(timeout=timeout)
        return not thread.is_alive()

    def enqueue(self, operation_id: str) -> None:
        with self._queued_lock:
            if operation_id in self._queued:
                return
            self._queued.add(operation_id)
        self._queue.put(operation_id)

    def _worker(self) -> None:
        while not self._stop_event.is_set():
            try:
                operation_id = self._queue.get(timeout=0.5)
            except queue.Empty:
                now = time.monotonic()
                operation_id = next(
                    (item for item, (_pause, due) in self._retries.items() if due <= now), None
                )
            if operation_id is None:
                # A stop requested during _execute can leave its wakeup queued.
                # On restart it must not terminate the new worker or discard
                # pending operation IDs; the loop checks the current stop flag.
                continue
            with self._queued_lock:
                self._queued.discard(operation_id)
            try:
                if operation_id in self._retries:
                    self._recover(self.store.get_operation(operation_id))
                self._execute(operation_id)
            except Exception:
                logging.exception("Operation %s stopped, and could not store it", operation_id)
                self._try_later(operation_id)
            else:
                self._retries.pop(operation_id, None)

    def _try_later(self, operation_id: str) -> None:
        pause = self._retries.get(operation_id, (FIRST_RETRY_SECONDS / 2, 0.0))[0] * 2
        pause = min(pause, LONGEST_RETRY_SECONDS)
        self._retries[operation_id] = (pause, time.monotonic() + pause)
        logging.warning("Operation %s is tried again in %d seconds", operation_id, pause)

    def _recover_interrupted(self) -> None:
        for operation in self.store.list_operations(active_only=True, limit=500):
            self._recover(operation)

    def _recover(self, operation: OperationRecord) -> None:
        """Make the journal of an operation ready for another attempt at it."""

        if (
            operation.state in TERMINAL_OPERATION_STATES
            or operation.state == OperationState.HANDOFF_PENDING
        ):
            return
        if operation.state != OperationState.ROLLING_BACK:
            for task in self.store.operation_tasks(operation.id):
                if task.state != TaskState.RUNNING:
                    continue
                # Without its journal a stop had not got as far as the service.
                stopped_nothing = (
                    task.task.kind == "stop_service"
                    and not service_stop_journal(
                        self.context.layout, operation.id, task.task.id
                    ).is_file()
                )
                self.store.update_operation_task(
                    operation.id,
                    task.task.id,
                    state=TaskState.PENDING,
                    attempt=task.attempt - stopped_nothing,
                    result=task.result,
                    error={
                        "code": "manager_interrupted",
                        "message": "Task will be inspected and resumed.",
                    },
                )
            operation.state = OperationState.QUEUED
            operation.current_task_id = None
            operation.detail = None
            operation.updated_at = self._now()
            self.store.update_operation(operation)
        self.context.event_sink.emit(
            "operation.recovered",
            {"operation_id": operation.id},
            operation_id=operation.id,
        )

    def _execute(self, operation_id: str) -> None:
        # From its first change on the operation holds the lifecycle-wide lock:
        # for that task and all after it, rollback and finalization included.
        # Direct API mutations use the same lock non-blockingly and therefore
        # fail fast. While the operation only downloads and unpacks, the lock is
        # free, and services start and stop as usual.
        lifecycle = _Lifecycle(self.lifecycle_lock)
        try:
            self._execute_in(lifecycle, operation_id)
        except _ManagerStops:
            logging.info("Operation %s waits for the next start of the Manager", operation_id)
        finally:
            lifecycle.release()

    def _execute_in(self, lifecycle: _Lifecycle, operation_id: str) -> None:
        operation = self.store.get_operation(operation_id)
        if (
            operation.state in TERMINAL_OPERATION_STATES
            or operation.state == OperationState.HANDOFF_PENDING
        ):
            return
        plan = self.store.get_plan(operation.plan_id)
        cancellation = _StoreCancellation(self.store, operation.id)
        task_records = self.store.operation_tasks(operation.id)
        results = {
            task.task.id: task.result
            for task in task_records
            if task.state == TaskState.SUCCEEDED
            or (
                operation.state == OperationState.ROLLING_BACK
                and task.state == TaskState.ROLLED_BACK
            )
        }
        execution = OperationTaskContext(
            context=self.context,
            store=self.store,
            registry=self.registry,
            supervisor=self.supervisor,
            operation=operation,
            plan=plan,
            prior_results=results,
            cancellation=cancellation,
            release_authority=self.release_authority,
            service_spec_factory=self.service_spec_factory,
        )
        if operation.state == OperationState.ROLLING_BACK:
            lifecycle.take()
            self._resume_rollback(execution, operation)
            return
        if has_begun(task_records):
            lifecycle.take()
        operation.state = OperationState.RUNNING
        operation.updated_at = self._now()
        self.store.update_operation(operation)
        self._event(operation, "operation.running", {})
        failure: Exception | None = None
        try:
            if plan_touches_audio_cpp(plan) and not any(item.attempt for item in task_records):
                self._refuse_beside_an_older_application()
            for original_record in task_records:
                current_records = self.store.operation_tasks(operation.id)
                task_record = next(
                    record
                    for record in current_records
                    if record.task.id == original_record.task.id
                )
                left_out = self._left_out(operation)
                if task_record.task.component_id in left_out:
                    # Undoing it was interrupted, or this task never ran.
                    self._undo_left_out(execution, left_out)
                    continue
                if task_record.state == TaskState.SUCCEEDED:
                    continue
                cancellation.raise_if_requested()
                self._assert_dependencies(task_record, current_records, left_out)
                if task_record.task.kind not in PREPARING_KINDS:
                    self._begin_changes(execution, task_record, lifecycle)
                try:
                    self._run_task(execution, task_record)
                except CancellationRequested:
                    raise
                except Exception as error:
                    cancellation.raise_if_requested()
                    if not self._leave_out(execution, task_record.task, error):
                        raise
                    self._update_progress(operation, task_records)
                    continue
                completed_record = next(
                    record
                    for record in self.store.operation_tasks(operation.id)
                    if record.task.id == task_record.task.id
                )
                results[task_record.task.id] = completed_record.result
                execution.prior_results = results
                self._update_progress(operation, task_records)
                if completed_record.result.get(
                    "manager_handoff_pending"
                ) or completed_record.result.get("external_handoff_pending"):
                    if self.manager_handoff_callback is None:
                        raise RuntimeError("Manager handoff coordination is unavailable.")
                    operation.state = OperationState.HANDOFF_PENDING
                    operation.current_task_id = task_record.task.id
                    operation.updated_at = self._now()
                    self.store.update_operation(operation)
                    self._event(
                        operation,
                        "operation.external_handoff_pending",
                        {
                            "task_id": task_record.task.id,
                            "handoff_kind": completed_record.result.get(
                                "handoff_kind",
                                "manager-update",
                            ),
                            "version": completed_record.result.get("version"),
                        },
                    )
                    self.manager_handoff_callback(
                        execution,
                        completed_record.result,
                    )
                    return
            cancellation.raise_if_requested()
            operation.state = OperationState.SUCCEEDED
            operation.progress = 1.0
            operation.current_task_id = None
            operation.finished_at = self._now()
            operation.updated_at = operation.finished_at
            self._commit_success(execution, operation)
        except _ManagerStops:
            raise
        except CancellationRequested as error:
            failure = error
        except Exception as error:
            failure = error
            payload = self._error_payload(error)
            logging.exception(
                "Operation %s failed in task %s [%s]",
                operation.id,
                operation.current_task_id or "unknown",
                payload["code"],
            )
        # Not within the handlers above: what goes wrong while undoing would name
        # this failure as its own cause.
        if failure is not None:
            lifecycle.take()
            self._rollback(
                execution,
                operation,
                failure,
                cancelled=isinstance(failure, CancellationRequested),
            )
        else:
            cleanup_warnings: list[dict] = []
            try:
                self.task_handler.finalize(execution, succeeded=True)
            except Exception as cleanup_error:
                logging.exception(
                    "Post-commit cleanup failed for operation %s",
                    operation.id,
                )
                cleanup_warnings.append(self._error_payload(cleanup_error))
                operation.recovery = {
                    **operation.recovery,
                    "cleanup_warnings": cleanup_warnings,
                }
                try:
                    self.store.update_operation(operation)
                except Exception:
                    logging.exception(
                        "Could not persist cleanup warning for operation %s",
                        operation.id,
                    )
                try:
                    self._event(
                        operation,
                        "operation.cleanup_warning",
                        {"warnings": cleanup_warnings},
                    )
                except Exception:
                    logging.exception(
                        "Could not persist cleanup event for operation %s",
                        operation.id,
                    )
            try:
                self._event(
                    operation,
                    "operation.succeeded",
                    {"cleanup_warnings": cleanup_warnings},
                )
            except Exception:
                # The terminal operation and component configuration are
                # already committed. An event-journal failure must never
                # trigger a filesystem rollback after that commit boundary.
                logging.exception(
                    "Could not persist success event for operation %s",
                    operation.id,
                )

    def _refuse_beside_an_older_application(self) -> None:
        """Pandrator before 0.23.4 loses what follows a job that runs already.

        It refuses every new job until the operation ends, the next stage of the
        present work included. So nothing may be running when it begins.
        """

        if not self._application_may_work():
            return
        installed = installed_pandrator(self.context)
        if installed is None or is_newer(WORKS_BESIDE_DOWNLOADS_SINCE, installed):
            ensure_application_quiescent_for_model_maintenance(self.context.layout)

    def _begin_changes(
        self,
        execution: OperationTaskContext,
        record: OperationTaskRecord,
        lifecycle: _Lifecycle,
    ) -> None:
        """Let nobody else start or stop programs from here on.

        A service is stopped once no work needs it. New work is kept out by the
        journal: the task is stored as running, and Pandrator reads that before
        it admits a job. So the last look comes after that; if it finds a job
        that was faster, the task is set back and the way is open again.
        """

        operation = execution.operation
        layout = self.context.layout

        def unless() -> None:
            if self._stop_event.is_set():
                raise _ManagerStops()
            execution.check_cancelled()

        if (
            record.task.kind != "stop_service"
            # Pandrator puts its own work aside when it is asked to stop.
            or record.task.component_id == PRODUCT_COMPONENT
            or service_stop_journal(layout, operation.id, record.task.id).is_file()
        ):
            lifecycle.take(unless)
            return
        # The services that this plan still has to stop are stopped together.
        finished = {
            item.task.id
            for item in self.store.operation_tasks(operation.id)
            if item.state == TaskState.SUCCEEDED
        }
        engines = {
            str(task.component_id)
            for task in execution.plan.tasks
            if task.kind == "stop_service" and task.id not in finished
        } - {PRODUCT_COMPONENT}
        begun = lifecycle.held
        operation.current_task_id = record.task.id
        while True:
            waiting = self._work(engines, final=False)
            if waiting is None:
                lifecycle.take(unless)
                self.store.update_operation_task(
                    operation.id,
                    record.task.id,
                    state=TaskState.RUNNING,
                    attempt=record.attempt + 1,
                    started_at=self._now(),
                )
                waiting = self._work(engines, final=True)
                if waiting is None:
                    operation.detail = None
                    return
                self.store.update_operation_task(
                    operation.id,
                    record.task.id,
                    state=TaskState.PENDING,
                    attempt=record.attempt,
                )
                if not begun:
                    lifecycle.release()
            self._say(operation, waiting)
            self._pause(unless)

    def _work(self, engines: Collection[str], *, final: bool) -> str | None:
        """What has to finish before these engines can be stopped, in words."""

        try:
            if not self._application_may_work():
                return None
            work = work_in_the_way(self.context.layout, engines, final=final)
        except (ManagerError, sqlite3.Error) as error:
            # Another program may hold either database for a moment.
            refused = error.__cause__ if isinstance(error, ManagerError) else error
            code = getattr(refused, "sqlite_errorcode", None) or 0
            if code & 0xFF not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                raise
            return "Waiting until Pandrator says what it is working on"
        return waiting_for(work) if work else None

    def _application_may_work(self) -> bool:
        """False if it does not; what its database calls running is no work then.

        Only a worker ends a job. Without one nothing uses an engine, and a job in
        the queue would be waited for in vain: none starts while the engine changes.
        """

        # Without a supervisor nobody knows.
        return self.supervisor is None or self.supervisor.runs_or_comes_back(
            PANDRATOR_WORKER_SERVICES
        )

    def _say(self, operation: OperationRecord, detail: str) -> None:
        if operation.detail == detail:
            return
        operation.detail = detail
        operation.updated_at = self._now()
        try:
            self.store.update_operation(operation)
        except sqlite3.Error:
            logging.warning("Could not store what %s waits for", operation.id)
            operation.detail = None

    @staticmethod
    def _pause(unless: Callable[[], None]) -> None:
        until = time.monotonic() + WORK_LOOK_SECONDS
        while True:
            unless()
            left = until - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(0.25, left))

    @staticmethod
    def _left_out(operation: OperationRecord) -> dict[str, dict[str, Any]]:
        """The optional components a first installation goes on without."""

        recorded = operation.recovery.get("left_out")
        return dict(recorded) if isinstance(recorded, dict) else {}

    def _leave_out(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
        error: Exception,
    ) -> bool:
        """Let a first installation finish without an extra that failed.

        Undoing everything would leave a new user with no Pandrator because a
        speech engine could not be built. Only an operation that installs
        Pandrator itself does this; a later change of one engine is undone
        whole, as is a failure of Pandrator or of something it needs.
        """

        plan = execution.plan
        inspection = plan.inspections.get(PRODUCT_COMPONENT)
        desired = plan.desired.get(PRODUCT_COMPONENT)
        if (
            task.component_id is None
            or desired is None
            or not desired.present
            or inspection is None
            or inspection.state not in {ComponentState.ABSENT, ComponentState.UNKNOWN}
        ):
            return False
        failed = {task.component_id}
        while True:
            dependents = {
                component_id
                for component_id in plan.desired
                if component_id not in failed
                and failed.intersection(self.registry.definition(component_id).dependencies)
            }
            if not dependents:
                break
            failed |= dependents
        if PRODUCT_COMPONENT in failed:
            return False
        operation = execution.operation
        payload = self._error_payload(error)
        explained = explain(error, folder=self.context.layout.root)
        if explained is not None:
            payload["explanation"] = explained.explanation
        left_out = {
            **self._left_out(operation),
            **{component_id: payload for component_id in sorted(failed)},
        }
        # Recorded first, so an interrupted undo is picked up on restart.
        operation.recovery = {**operation.recovery, "left_out": left_out}
        operation.updated_at = self._now()
        self.store.update_operation(operation)
        for component_id in sorted(failed):
            self._event(
                operation,
                "operation.component_left_out",
                {"error": payload},
                component_id=component_id,
            )
        self._undo_left_out(execution, left_out)
        return True

    def _undo_left_out(
        self,
        execution: OperationTaskContext,
        left_out: dict[str, dict[str, Any]],
    ) -> None:
        operation = execution.operation
        for record in reversed(self.store.operation_tasks(operation.id)):
            if record.task.component_id not in left_out or record.state in {
                TaskState.ROLLED_BACK,
                TaskState.SKIPPED,
            }:
                continue
            untouched = record.state == TaskState.PENDING and not record.attempt
            if not untouched:
                self.task_handler.rollback(execution, record.task, record.result)
            self.store.update_operation_task(
                operation.id,
                record.task.id,
                state=TaskState.SKIPPED if untouched else TaskState.ROLLED_BACK,
                attempt=record.attempt,
                result=record.result,
                error=record.error,
                started_at=record.started_at,
                finished_at=record.finished_at or self._now(),
            )
            execution.prior_results.pop(record.task.id, None)

    @staticmethod
    def _assert_dependencies(
        selected: OperationTaskRecord,
        records: list[OperationTaskRecord],
        left_out: Collection[str] = (),
    ) -> None:
        states = {record.task.id: record.state for record in records}
        waived = {record.task.id for record in records if record.task.component_id in left_out}
        incomplete = [
            dependency
            for dependency in selected.task.dependencies
            if states.get(dependency) != TaskState.SUCCEEDED and dependency not in waived
        ]
        if incomplete:
            raise RuntimeError(
                f"Task {selected.task.id} has incomplete dependencies: " + ", ".join(incomplete)
            )

    def _run_task(
        self,
        execution: OperationTaskContext,
        record: OperationTaskRecord,
    ) -> None:
        now = self._now()
        attempt = record.attempt + 1
        operation = execution.operation
        operation.current_task_id = record.task.id
        operation.updated_at = now
        self.store.update_operation(operation)
        self.store.update_operation_task(
            operation.id,
            record.task.id,
            state=TaskState.RUNNING,
            attempt=attempt,
            started_at=now,
        )
        self._event(
            operation,
            "operation.task_started",
            {
                "task_id": record.task.id,
                "label": record.task.label,
                "attempt": attempt,
            },
            component_id=record.task.component_id,
        )
        result: dict = {}
        progress = _TaskProgress(
            self,
            operation,
            self.store.operation_tasks(operation.id),
            record.task.id,
            stall_seconds=(
                PROGRESS_STALL_SECONDS if record.task.kind in _STALL_WATCHED_KINDS else None
            ),
        )
        execution.report_progress = progress
        try:
            result = self.task_handler.execute(execution, record.task)
            if self.fault_injector is not None:
                self.fault_injector(operation, record.task, result)
        except Exception as error:
            progress.close()
            operation.detail = None
            finished = self._now()
            self.store.update_operation_task(
                operation.id,
                record.task.id,
                state=TaskState.FAILED,
                attempt=attempt,
                result=result,
                error=self._error_payload(error),
                started_at=now,
                finished_at=finished,
            )
            self._event(
                operation,
                "operation.task_failed",
                {
                    "task_id": record.task.id,
                    "error": self._error_payload(error),
                },
                component_id=record.task.component_id,
            )
            raise
        progress.close()
        operation.detail = None
        finished = self._now()
        keep_installation = bool(isinstance(result, dict) and result.get("keep_installation"))
        self.store.update_operation_task(
            operation.id,
            record.task.id,
            state=TaskState.SUCCEEDED,
            attempt=attempt,
            result=result,
            started_at=now,
            finished_at=finished,
            consume_cancellation=keep_installation,
        )
        self._event(
            operation,
            "operation.task_succeeded",
            {"task_id": record.task.id},
            component_id=record.task.component_id,
        )

    def _update_progress(
        self,
        operation: OperationRecord,
        original_records: list[OperationTaskRecord],
    ) -> None:
        current = self.store.operation_tasks(operation.id)
        weights = _task_weights(record.task for record in original_records)
        total = sum(weights.values()) or 1
        left_out = self._left_out(operation)
        completed = sum(
            weights[record.task.id]
            for record in current
            if record.state == TaskState.SUCCEEDED or record.task.component_id in left_out
        )
        operation.progress = max(operation.progress, min(1.0, completed / total))
        operation.updated_at = self._now()
        self.store.update_operation(operation)
        self._event(
            operation,
            "operation.progress",
            {"progress": operation.progress},
        )

    def _commit_success(
        self,
        execution: OperationTaskContext,
        operation: OperationRecord,
    ) -> None:
        inspections = {}
        left_out = self._left_out(operation)
        # A plan with nothing to do changes no setting: what is installed would
        # no longer be what is saved.
        selected = {
            component_id: desired
            for component_id, desired in execution.plan.desired.items()
            # What is gone already needs no task, and is not wanted any more all the same.
            if component_id not in left_out and (execution.plan.tasks or not desired.present)
        }
        for component_id, desired in selected.items():
            inspection = self.registry.driver(component_id).inspect(
                self.context,
                self.registry.definition(component_id),
                desired,
            )
            inspections[component_id] = inspection
        released_owned_paths = tuple(
            Path(str(moved["source"]))
            for result in execution.prior_results.values()
            for moved in result.get("moved") or ()
            if moved.get("source")
        )
        claimed_owned_paths = tuple(
            (
                Path(str(ownership["path"])),
                str(ownership["owner_kind"]),
                str(ownership["owner_id"]),
                dict(ownership.get("evidence") or {}),
            )
            for result in execution.prior_results.values()
            for ownership in (result.get("ownership"),)
            if isinstance(ownership, dict)
            and ownership.get("path")
            and ownership.get("owner_kind")
            and ownership.get("owner_id")
        )
        release_activations = [
            result["release_activation"]
            for result in execution.prior_results.values()
            if isinstance(result.get("release_activation"), dict)
        ]
        if len(release_activations) > 1:
            raise RuntimeError("An operation cannot publish more than one product release.")
        self.store.commit_operation_success(
            operation,
            inspections=inspections,
            desired=selected,
            expected_revision=execution.plan.expected_revision,
            claimed_owned_paths=claimed_owned_paths,
            released_owned_paths=released_owned_paths,
            release_activation=(release_activations[0] if release_activations else None),
        )

    def _resume_rollback(
        self,
        execution: OperationTaskContext,
        operation: OperationRecord,
    ) -> None:
        persisted_cause = operation.recovery.get("rollback_cause")
        if (
            isinstance(persisted_cause, dict)
            and isinstance(persisted_cause.get("code"), str)
            and isinstance(persisted_cause.get("message"), str)
        ):
            code = persisted_cause["code"]
            message = persisted_cause["message"]
            persisted_details = persisted_cause.get("details")
            details = persisted_details if isinstance(persisted_details, dict) else None
        else:
            code = (
                operation.error_code if operation.error_code is not None else "manager_interrupted"
            )
            message = (
                operation.error_message
                if operation.error_message is not None
                else "Interrupted rollback resumed."
            )
            details = None
        persisted_cancelled = operation.recovery.get("rollback_cancelled")
        cancelled = (
            persisted_cancelled
            if isinstance(persisted_cancelled, bool)
            else operation.error_code == "cancelled"
        )
        cause = ManagerError(code, message, details)
        self._stop_before_undoing(operation)
        self._rollback(execution, operation, cause, cancelled=cancelled)

    @staticmethod
    def _is_to_undo(record: OperationTaskRecord) -> bool:
        return record.state in {
            TaskState.SUCCEEDED,
            TaskState.FAILED,
            TaskState.RUNNING,
        } or (record.state == TaskState.PENDING and record.attempt > 0)

    def _stop_before_undoing(self, operation: OperationRecord) -> None:
        """Stop what was started again after the undoing had failed.

        A folder cannot be taken back while a program runs from it. The record of
        the stop says anew what runs now, and undoing that task starts it again.
        """

        if self.supervisor is None:
            return
        records = self.store.operation_tasks(operation.id)
        held = {
            record.task.component_id
            for record in records
            if record.task.kind == "activate_component" and self._is_to_undo(record)
        }
        running = [
            service
            for service in self.supervisor.snapshot()
            if service.component_id in held and service.process is not None
        ]
        application = {
            service.id for service in running if service.component_id == PRODUCT_COMPONENT
        }
        engines = {service.component_id for service in running} - {PRODUCT_COMPONENT}

        def unless() -> None:
            if self._stop_event.is_set():
                raise _ManagerStops()

        while engines and (waiting := self._work(engines, final=False)) is not None:
            self._say(operation, waiting)
            self._pause(unless)
        work = ApplicationWork(self.supervisor, saved_secret(self.context.layout.credential))
        if application:
            # No task of an update stops Pandrator alone, so undoing them starts nothing.
            # The stop before may have ended only some of it.
            application.update(operation.recovery.get("starts_again", ()))
            operation.recovery = {**operation.recovery, "starts_again": sorted(application)}
            self.store.update_operation(operation)
            try:
                work.pause(
                    goes_on=True,
                    report=lambda detail: self._say(operation, detail),
                    cancellation=DirectStartSignal(self._stop_event),
                )
            except CancellationRequested as stopped:
                raise _ManagerStops() from stopped
        for record in records:
            service = next(
                (item for item in running if item.component_id == record.task.component_id), None
            )
            if (
                service is not None
                and record.task.kind == "stop_service"
                and record.state == TaskState.ROLLED_BACK
            ):
                self.store.update_operation_task(
                    operation.id,
                    record.task.id,
                    state=TaskState.SUCCEEDED,
                    attempt=record.attempt,
                    result={
                        "service_id": service.id,
                        "was_running": True,
                        "desired_running": service.desired_running,
                    },
                )
        try:
            for service in reversed(running):
                self.supervisor.stop(service.id)
        except Exception:
            if application:
                work.go_on()
            raise

    def _rollback(
        self,
        execution: OperationTaskContext,
        operation: OperationRecord,
        cause: Exception,
        *,
        cancelled: bool,
    ) -> None:
        error_payload = self._error_payload(cause)
        failure = operation.recovery.get("failure")
        if isinstance(failure, dict) and "retry_when_undone" in failure:
            failure = {**failure, "retry": failure["retry_when_undone"]}
            del failure["retry_when_undone"]
        if failure is None:
            explained = explain(cause, folder=self.context.layout.root)
            if explained is not None:
                failure = {"explanation": explained.explanation, "retry": explained.retry}
        kept = {} if failure is None else {"failure": failure}
        operation.detail = None
        operation.state = OperationState.ROLLING_BACK
        operation.error_code = "cancelled" if cancelled else str(error_payload["code"])
        operation.error_message = str(error_payload["message"])
        cause_kept = {"rollback_cause": error_payload, "rollback_cancelled": cancelled}
        operation.recovery = {**operation.recovery, **kept, **cause_kept}
        # Trying to undo it once more starts without what hindered it before.
        for outdated in ("actions", "rollback_errors"):
            operation.recovery.pop(outdated, None)
        operation.updated_at = self._now()
        self.store.update_operation(operation)
        self._event(
            operation,
            "operation.rolling_back",
            {"error": error_payload},
        )
        rollback_errors: list[dict] = []
        for record in reversed(self.store.operation_tasks(operation.id)):
            # A task can change files before its terminal result is persisted.
            # Startup requeues interrupted tasks as PENDING with their prior
            # attempt count. Cancellation before retry must still undo them.
            if not self._is_to_undo(record):
                continue
            try:
                self.task_handler.rollback(
                    execution,
                    record.task,
                    record.result,
                )
            except Exception as rollback_error:
                logging.exception(
                    "Rollback failed for operation %s task %s",
                    operation.id,
                    record.task.id,
                )
                rollback_errors.append(self._not_undone(record.task, rollback_error))
                continue
            # If this cannot be stored, the undoing stops here and goes on later.
            self.store.update_operation_task(
                operation.id,
                record.task.id,
                state=TaskState.ROLLED_BACK,
                attempt=record.attempt,
                result=record.result,
                error=record.error,
                started_at=record.started_at,
                finished_at=record.finished_at or self._now(),
            )
        # Failed rollback still needs its staging journals and backup material.
        if not rollback_errors:
            try:
                self.task_handler.finalize(execution, succeeded=False)
            except Exception as cleanup_error:
                logging.exception(
                    "Rollback finalization failed for operation %s",
                    operation.id,
                )
                rollback_errors.append(self._not_undone(None, cleanup_error))
        if again := operation.recovery.get("starts_again"):
            self._say(operation, "Starting Pandrator again")
            try:
                self.task_handler.start_application_again(execution, again)
            except Exception:
                # What was undone stays undone.
                logging.exception("Pandrator did not start again after the undoing.")
                by_hand = "Pandrator did not start again by itself: open it from the Manager."
                failure = kept.get("failure")
                if isinstance(failure, dict):
                    said = str(failure.get("explanation") or "").strip()
                    kept = {"failure": {**failure, "explanation": f"{said} {by_hand}".strip()}}
                else:
                    operation.error_message = f"{operation.error_message} {by_hand}".strip()
        operation.current_task_id = None
        operation.finished_at = self._now()
        operation.updated_at = operation.finished_at
        operation.recovery = {**kept, "rollback_errors": rollback_errors}
        if rollback_errors:
            operation.state = OperationState.RECOVERY_REQUIRED
            operation.recovery.update(cause_kept)
            self._offer_to_undo(operation)
        else:
            operation.state = OperationState.CANCELLED if cancelled else OperationState.FAILED
        self.store.update_operation(operation)
        self._event(
            operation,
            f"operation.{operation.state.value}",
            {
                "error": self._error_payload(cause),
                "rollback_errors": rollback_errors,
            },
        )

    def _not_undone(self, task: TaskSpec | None, error: Exception) -> dict[str, Any]:
        """What is not as it was before, and why, in plain words."""

        label = str(task.component_id or "") if task is not None else ""
        with contextlib.suppress(KeyError):
            label = self.registry.definition(label).label
        kind = task.kind if task is not None else "finalize"
        said = _NOT_UNDONE.get(kind, "“{task}” could not be undone").format(
            label=label, task=task.label if task is not None else ""
        )
        explained = explain(error, folder=self.context.layout.root)
        reason = explained.explanation if explained is not None else str(error)[:500]
        return {
            "task_id": task.id if task is not None else "finalize",
            "error": self._error_payload(error),
            "explanation": f"{said}. {reason}".strip(),
        }

    @staticmethod
    def _offer_to_undo(operation: OperationRecord) -> None:
        """The way out is to finish the undoing. Nothing new may begin before that."""

        recovery = {**operation.recovery, "actions": [FINISH_UNDO]}
        failure = recovery.get("failure")
        if isinstance(failure, dict):
            recovery["failure"] = {
                **failure,
                "retry": False,
                "retry_when_undone": bool(failure.get("retry")),
            }
        operation.recovery = recovery

    def _offer_to_finish_undoing(self) -> None:
        """Offer it for what a Manager before this one left half undone, too."""

        for operation in self.store.list_operations(limit=500):
            errors = operation.recovery.get("rollback_errors")
            if (
                operation.state != OperationState.RECOVERY_REQUIRED
                or not isinstance(errors, list)
                or not errors
                or "actions" in operation.recovery
                or not (self.context.layout.staging / operation.id).is_dir()
            ):
                continue
            tasks = {item.task.id: item.task for item in self.store.operation_tasks(operation.id)}
            operation.recovery = {
                **operation.recovery,
                "rollback_errors": [
                    {
                        **item,
                        "explanation": self._not_undone(
                            tasks.get(str(item.get("task_id"))),
                            RuntimeError(str((item.get("error") or {}).get("message") or "")),
                        )["explanation"],
                    }
                    for item in errors
                ],
            }
            self._offer_to_undo(operation)
            if can_undo(self.store, operation):
                self.store.update_operation(operation)

    def _event(
        self,
        operation: OperationRecord,
        event_type: str,
        payload: dict,
        *,
        component_id: str | None = None,
    ) -> None:
        self.context.event_sink.emit(
            event_type,
            {"operation_id": operation.id, **payload},
            operation_id=operation.id,
            component_id=component_id,
        )

    @staticmethod
    def _error_payload(error: Exception) -> dict[str, Any]:
        if isinstance(error, ManagerError):
            payload: dict[str, Any] = {
                "code": error.code,
                "message": error.message[:2000],
            }
            if error.details:
                payload["details"] = dict(error.details)
            return payload
        return {
            "code": type(error).__name__.lower(),
            "message": str(error)[:2000],
        }

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self.context.clock.time(), timezone.utc)
