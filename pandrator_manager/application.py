"""Manager composition root and transport-independent use cases."""

from __future__ import annotations

import json
import logging
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from packaging.version import Version

from ._version import __version__
from .components import ComponentRegistry, builtin_registry
from .components.host import compute_choices, detect_compute
from .computer import ComputerProbe
from .context import ManagerContext, WorkspaceLayout
from .control_files import atomic_write
from .doctor import ManagerDoctor
from .errors import ConflictError, ManagerError
from .legacy import LegacyImporter
from .lifecycle import LifecyclePlanner, unused_export_destination
from .model_maintenance import can_undo
from .models import (
    ComponentInspection,
    DesiredComponentState,
    DoctorReport,
    LegacyImportReport,
    ManagerStatus,
    OperationKind,
    OperationPlan,
    OperationRecord,
    OperationState,
)
from .planning import Planner
from .releases import ReleaseAuthority, ReleasePlanner, TrustStore
from .releases.discovery import fetch_manager_manifest, manager_manifest_url
from .state import ManagerStore, StoreEventSink
from .updates import UpdateCheck, newest_tag


class OperationQueue(Protocol):
    def enqueue(self, operation_id: str) -> None: ...


class _DoctorRun:
    """One Doctor inspection under way, which later requests wait for and share."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.report: DoctorReport | None = None
        self.error: BaseException | None = None


_LIBRARY_CHECK_FILENAME = "library-check.json"


def _read_last_library_check(layout: WorkspaceLayout) -> dict | None:
    """The last complete library check, or None when absent or damaged."""

    try:
        payload = json.loads((layout.state / _LIBRARY_CHECK_FILENAME).read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


class _LibraryCheckRun:
    """One full SQLite library check with its progress and dated last result."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.started_at = datetime.now(timezone.utc)
        self.finished_at: datetime | None = None
        self.steps = 0
        self.pages_total: int | None = None
        self.result: dict[str, Any] | None = None

    def progress(self, steps: int, pages_total: int) -> None:
        self.steps = steps
        self.pages_total = pages_total

    def payload(self, *, running: bool) -> dict[str, Any]:
        estimate = None
        if self.pages_total:
            from .doctor import _STEPS_PER_PAGE_ESTIMATE

            estimate = min(
                99.0,
                self.steps / (self.pages_total * _STEPS_PER_PAGE_ESTIMATE) * 100,
            )
        if not running and self.result is not None:
            estimate = 100.0 if self.result.get("status") == "ok" else estimate
        return {
            "running": running,
            "started_at": self.started_at.isoformat(),
            "finished_at": (self.finished_at.isoformat() if self.finished_at else None),
            "pages_total": self.pages_total,
            "steps": self.steps,
            "estimated_percent": estimate,
            "result": self.result,
        }


class ManagerApplication:
    def __init__(
        self,
        context: ManagerContext,
        store: ManagerStore,
        registry: ComponentRegistry,
    ) -> None:
        self.store = store
        self.registry = registry
        self.context = context.with_event_sink(StoreEventSink(store))
        self.planner = Planner(self.context, registry)
        self.lifecycle_planner = LifecyclePlanner(self.context)
        self.release_authority = ReleaseAuthority(
            self.context,
            store,
        )
        self.release_planner = ReleasePlanner(
            self.context,
            registry,
            self.release_authority,
        )
        self.instance_id: str | None = None
        self.operation_queue: OperationQueue | None = None
        # All durable operations and direct runtime mutations in the daemon
        # share this process-local lock.  It is intentionally owned by the
        # application so every composition path can use the same instance.
        self.lifecycle_lock = threading.RLock()
        self.computer = ComputerProbe()
        self.updates = UpdateCheck(
            self.context,
            components=self.list_components,
            manager_release=lambda: str(self.manager_update()["version"]),
            pandrator_release=lambda: newest_tag(
                self.context,
                str(self.registry.definition("pandrator").repo_url),
            ),
        )
        self._doctor_lock = threading.Lock()
        self._doctor_run: _DoctorRun | None = None
        self._library_check_lock = threading.Lock()
        self._library_check_run: _LibraryCheckRun | None = None
        self._last_library_check = _read_last_library_check(context.layout)

    def configure_release_trust(self, trust_root: TrustStore) -> None:
        """Inject a test/release-qualification root at the composition boundary."""

        self.release_authority = ReleaseAuthority(
            self.context,
            self.store,
            trust_root=trust_root,
        )
        self.release_planner = ReleasePlanner(
            self.context,
            self.registry,
            self.release_authority,
        )

    def attach_operation_queue(self, operation_queue: OperationQueue) -> None:
        """Attach the daemon-owned durable executor.

        Keeping this as a small protocol lets the application remain usable for
        read-only/offline planning tests without constructing process services.
        """
        self.operation_queue = operation_queue

    def pandrator_runtime_environment(self) -> dict[str, str]:
        """Project manager-owned installation choices into the application.

        These are defaults, not user workflow settings.  Keeping the projection
        here means both initial daemon composition and later spec refreshes use
        the same persisted desired state.
        """

        desired = self.store.component_records().get("crispasr", (None, None))[0]
        if desired is None or not desired.present:
            return {}
        options = desired.options or {}
        environment: dict[str, str] = {}
        engine = str(options.get("engine") or "").strip()
        quantization = str(desired.quantization or options.get("quantization") or "").strip()
        if engine:
            environment["CRISPASR_DEFAULT_ENGINE"] = engine
        if quantization:
            environment["CRISPASR_DEFAULT_QUANTIZATION"] = quantization
        return environment

    def status(self) -> ManagerStatus:
        active = self.store.list_operations(active_only=True, limit=1)
        return ManagerStatus(
            manager_version=__version__,
            instance_id=self.instance_id,
            workspace=str(self.context.layout.workspace),
            configuration_revision=self.store.configuration_revision(),
            ready=True,
            capabilities=(
                "components",
                "planning",
                "durable_operations",
                "doctor",
                "diagnostic_bundle",
                "legacy_import",
                "uninstall_planning",
                "signed_release_plans",
                "side_by_side_application_activation",
            ),
            active_operation_id=active[0].id if active else None,
        )

    def doctor(self, *, supervisor=None, stop: threading.Event | None = None) -> DoctorReport:
        """Inspect the workspace, or share an inspection already under way.

        The inspection reads the whole application database. A client that
        gives up waiting and asks again joins the running inspection instead
        of starting a second full read beside it. ``stop`` abandons that read
        when the Manager shuts down.
        """

        with self._doctor_lock:
            run = self._doctor_run
            leading = run is None
            if run is None:
                run = self._doctor_run = _DoctorRun()
        if not leading:
            run.done.wait()
            if run.report is None:
                raise ManagerError(
                    "doctor_failed",
                    "The Doctor inspection this request joined did not finish.",
                    None,
                    500,
                ) from run.error
            return run.report
        try:
            run.report = ManagerDoctor(
                self.context,
                self.store,
                self.registry,
                supervisor=supervisor,
                stop=stop,
                library_check=self._last_library_check,
            ).inspect()
            return run.report
        except BaseException as error:
            run.error = error
            raise
        finally:
            with self._doctor_lock:
                self._doctor_run = None
            run.done.set()

    def start_library_check(self, *, stop: threading.Event | None = None) -> dict[str, Any]:
        """Start one full SQLite check of the application library, or share it."""

        from .doctor import _full_library_check

        with self._library_check_lock:
            run = self._library_check_run
            if run is not None and not run.done.is_set():
                return run.payload(running=True)
            run = self._library_check_run = _LibraryCheckRun()

        def execute() -> None:
            try:
                run.result = _full_library_check(
                    self.context.layout.data / "pandrator.sqlite3",
                    progress=run.progress,
                    stop=stop,
                )
            except BaseException as error:
                run.result = {
                    "status": "error",
                    "path": str(self.context.layout.data / "pandrator.sqlite3"),
                    "error_type": type(error).__name__,
                    "message": str(error)[:300],
                }
            finally:
                run.finished_at = datetime.now(timezone.utc)
                payload = run.payload(running=False)
                if (run.result or {}).get("status") != "stopped":
                    self._last_library_check = payload
                    try:
                        atomic_write(
                            self.context.layout.state / _LIBRARY_CHECK_FILENAME,
                            json.dumps(
                                payload,
                                ensure_ascii=False,
                                sort_keys=True,
                            )
                            + "\n",
                        )
                    except OSError:
                        logging.warning("Could not save the last full library check result.")
                run.done.set()

        threading.Thread(
            target=execute,
            name="pandrator-manager-library-check",
            daemon=True,
        ).start()
        return run.payload(running=True)

    def library_check_status(self) -> dict[str, Any]:
        """Progress of a full library check, or its last dated result."""

        with self._library_check_lock:
            run = self._library_check_run
        if run is None:
            return {
                "running": False,
                "started_at": None,
                "finished_at": None,
                "pages_total": None,
                "steps": 0,
                "estimated_percent": None,
                "result": None,
                "last_check": self._last_library_check,
            }
        return {
            **run.payload(running=not run.done.is_set()),
            "last_check": self._last_library_check,
        }

    def legacy_report(self) -> LegacyImportReport | None:
        return LegacyImporter(
            self.context,
            self.store,
            self.registry,
        ).inspect()

    def import_legacy(
        self,
        *,
        source_digest: str,
        confirmed: bool,
    ) -> dict[str, Any]:
        if not confirmed:
            raise ManagerError(
                "confirmation_required",
                "Legacy import requires explicit confirmation.",
                http_status=409,
            )
        if not self.lifecycle_lock.acquire(blocking=False):
            raise ManagerError(
                "maintenance_in_progress",
                "Manager maintenance is active; retry the legacy import after it completes.",
                {"action": "legacy-import"},
                409,
            )
        try:
            if self.store.list_operations(active_only=True, limit=1):
                raise ConflictError("Legacy import cannot run while an operation is active.")
            importer = LegacyImporter(
                self.context,
                self.store,
                self.registry,
            )
            report = importer.inspect()
            if report is None:
                raise ManagerError(
                    "legacy_workspace_not_found",
                    "No legacy installer configuration was found.",
                    http_status=404,
                )
            if report.source_digest != source_digest:
                raise ConflictError(
                    "Legacy configuration changed after review.",
                    {
                        "reviewed_digest": source_digest,
                        "current_digest": report.source_digest,
                    },
                )
            revision, data_reconciliation = importer.apply_with_result(
                report,
                confirmed=True,
            )
            return {
                "status": ("already_imported" if report.already_imported else "imported"),
                "configuration_revision": revision,
                "conflicts": list(data_reconciliation.get("conflicts") or []),
                "data_reconciliation": data_reconciliation,
                "restart_manager_required": bool(report.positively_identified),
                "report": report.model_dump(mode="json"),
            }
        finally:
            self.lifecycle_lock.release()

    def list_components(self) -> list[dict[str, Any]]:
        stored = self.store.component_records()
        detected = detect_compute(self.context)
        result: list[dict[str, Any]] = []
        for definition in self.registry.definitions():
            desired = stored.get(definition.id, (None, None))[0]
            inspection = self._inspect_stored(definition.id, desired)
            result.append(
                {
                    "definition": definition.model_dump(mode="json"),
                    "desired": (desired.model_dump(mode="json") if desired is not None else None),
                    "inspection": inspection.model_dump(mode="json"),
                    "compute_choices": list(
                        compute_choices(
                            self.context,
                            definition,
                            detected=detected,
                        )
                    ),
                }
            )
        return result

    def summarize_components(self) -> list[dict[str, Any]]:
        """What the tray's menu needs of each component: no models, no choices."""

        stored = self.store.component_records()
        result: list[dict[str, Any]] = []
        for definition in self.registry.definitions():
            desired = stored.get(definition.id, (None, None))[0]
            result.append(
                {
                    "definition": definition.model_dump(
                        mode="json",
                        include={"id", "label", "service_key", "supported_actions"},
                    ),
                    "inspection": {"state": self._inspect_stored(definition.id, desired).state},
                }
            )
        return result

    def inspect_component(self, component_id: str) -> ComponentInspection:
        """One component as it stands, without a look at the others."""

        desired, _ = self.store.component_records().get(component_id, (None, None))
        return self._inspect_stored(component_id, desired)

    def _inspect_stored(
        self,
        component_id: str,
        desired: DesiredComponentState | None,
    ) -> ComponentInspection:
        """Inspect a component with its stored settings, or report why they fail.

        Stored settings can stop resolving on this host: a GPU backend that
        went away, or a model this Manager no longer offers. Reading the
        components must still answer for all of them, so the refusal becomes a
        problem on that component instead of failing the whole list (and with
        it the Manager page and the CLI's update of any other component).
        Planning those settings is still refused.
        """
        try:
            return self.planner.inspect(component_id, desired)
        except ValueError as error:
            if desired is None:
                raise
            inspection = self.planner.inspect(component_id, None)
            return inspection.model_copy(
                update={
                    "desired": desired,
                    "problems": (
                        *inspection.problems,
                        f"The stored settings cannot be used: {error}",
                    ),
                }
            )

    def plan(
        self,
        *,
        kind: OperationKind,
        desired: dict[str, DesiredComponentState],
        expected_revision: int | None = None,
        persist: bool = True,
        interface_language: str | None = None,
    ) -> OperationPlan:
        revision = self.store.configuration_revision()
        plan = self.planner.create_plan(
            kind=kind,
            desired=desired,
            expected_revision=revision if expected_revision is None else expected_revision,
            actual_revision=revision,
            persisted_desired={
                key: value[0] for key, value in self.store.component_records().items()
            },
            interface_language=interface_language,
        )
        if persist:
            self.store.save_plan(plan)
            self.context.event_sink.emit(
                "plan.created",
                {
                    "plan_id": plan.id,
                    "kind": plan.kind.value,
                    "digest": plan.digest,
                    "expires_at": plan.expires_at.isoformat(),
                },
            )
        return plan

    def release_plan(
        self,
        manifest: dict[str, Any],
        *,
        expected_revision: int | None = None,
        offline: bool = False,
        persist: bool = True,
    ) -> OperationPlan:
        revision = self.store.configuration_revision()
        plan = self.release_planner.create_plan(
            manifest,
            expected_revision=(revision if expected_revision is None else expected_revision),
            actual_revision=revision,
            offline=offline,
        )
        if persist:
            self.store.save_plan(plan)
            release = dict(plan.impacts.get("release") or {})
            self.context.event_sink.emit(
                "release.plan_created",
                {
                    "plan_id": plan.id,
                    "digest": plan.digest,
                    "expires_at": plan.expires_at.isoformat(),
                    "product": release.get("product"),
                    "version": release.get("version"),
                    "sequence": release.get("sequence"),
                },
            )
        return plan

    def manager_update(self) -> dict[str, Any]:
        """Discover and verify the canonical Manager update without activating it."""

        manifest = fetch_manager_manifest(self.context)
        release = self.release_authority.verify(
            manifest,
            expected_product="pandrator-manager",
        )
        available = Version(release.manifest.payload.version) > Version(__version__)
        return {
            "status": "available" if available else "current",
            "current_version": __version__,
            "version": release.manifest.payload.version,
            "channel": release.manifest.payload.channel,
            "published_at": release.manifest.payload.published_at.isoformat(),
            "manifest_url": manager_manifest_url(self.context),
            "manifest": manifest if available else None,
        }

    def uninstall_plan(
        self,
        *,
        expected_revision: int | None = None,
        purge_data: bool = False,
        export_data: str | Path | None = None,
        persist: bool = True,
    ) -> OperationPlan:
        revision = self.store.configuration_revision()
        plan = self.lifecycle_planner.create_uninstall_plan(
            expected_revision=(revision if expected_revision is None else expected_revision),
            actual_revision=revision,
            purge_data=purge_data,
            export_data=export_data,
        )
        if persist:
            self.store.save_plan(plan)
            self.context.event_sink.emit(
                "uninstall.plan_created",
                {
                    "plan_id": plan.id,
                    "digest": plan.digest,
                    "expires_at": plan.expires_at.isoformat(),
                    **dict(plan.impacts.get("uninstall") or {}),
                },
            )
        return plan

    def retry_plan(self, operation_id: str) -> OperationPlan:
        """Plan a failed operation's intent again, for review. Starts nothing."""

        operation = self.store.get_operation(operation_id)
        if (
            operation.state
            not in {
                OperationState.FAILED,
                OperationState.CANCELLED,
            }
            and not operation.recovery.get("left_out")
            and not operation.recovery.get("failed_start")
        ):
            raise ConflictError(
                "Only an operation that failed or was cancelled can be tried again.",
                {"operation_id": operation_id, "state": operation.state.value},
            )
        previous = self.store.get_plan(operation.plan_id)
        if previous.desired:
            return self.plan(kind=previous.kind, desired=dict(previous.desired))
        tasks = {task.kind: task for task in previous.tasks}
        verify = tasks.get("verify_release")
        if verify is not None:
            return self.release_plan(
                verify.inputs["manifest"],
                offline=bool(verify.inputs.get("offline")),
            )
        uninstall = previous.impacts.get("uninstall")
        if isinstance(uninstall, dict):
            # A removal that failed keeps its export, and none is overwritten.
            export = uninstall.get("export_data")
            return self.uninstall_plan(
                purge_data=bool(uninstall.get("purge_data")),
                export_data=unused_export_destination(export) if export else None,
            )
        raise ConflictError(
            "This operation cannot be planned again. Start it from the Manager instead.",
            {"operation_id": operation_id},
        )

    def operation_for_reading(self, operation: OperationRecord) -> dict[str, Any]:
        """As it is stored, but it offers to be undone only while that is possible."""

        said = operation.model_dump(mode="json")
        if "actions" in operation.recovery and not can_undo(self.store, operation):
            del said["recovery"]["actions"]
        return said

    def finish_undo(self, operation_id: str) -> OperationRecord:
        """Undo the rest of an operation that could not be undone to the end."""

        operation = self.store.get_operation(operation_id)
        if not can_undo(self.store, operation):
            raise ConflictError(
                "There is nothing to undo here any more: it is undone already, or these "
                "programs were changed again since.",
                {"operation_id": operation_id, "state": operation.state.value},
            )
        if self.operation_queue is None:
            raise ManagerError(
                "operation_engine_unavailable",
                "The Manager does not carry out operations at the moment. Start it again.",
                http_status=503,
            )
        operation.state = OperationState.ROLLING_BACK
        operation.finished_at = None
        operation.updated_at = datetime.fromtimestamp(self.context.clock.time(), timezone.utc)
        self.store.reopen_to_undo(
            operation,
            still=lambda: can_undo(self.store, self.store.get_operation(operation_id)),
        )
        self.operation_queue.enqueue(operation.id)
        return operation

    def submit_operation(
        self,
        *,
        plan_id: str,
        plan_digest: str,
        accepted_confirmations: tuple[str, ...],
        idempotency_key: str,
    ) -> tuple[OperationRecord, bool]:
        from .tls import refresh_ca_bundle

        refresh_ca_bundle(self.context.layout.state, environment=self.context.environment)
        plan = self.store.get_plan(plan_id)
        if plan.digest != plan_digest:
            from .errors import ConflictError

            raise ConflictError("Operation plan digest does not match.")
        required = {confirmation.key for confirmation in plan.confirmations}
        missing = required.difference(accepted_confirmations)
        if missing:
            from .errors import ConflictError

            raise ConflictError(
                "Operation plan confirmations are incomplete.",
                {"missing_confirmations": sorted(missing)},
            )
        now = datetime.fromtimestamp(
            self.context.clock.time(),
            timezone.utc,
        )
        record = OperationRecord(
            id=str(uuid.uuid4()),
            plan_id=plan.id,
            kind=plan.kind,
            state=OperationState.QUEUED,
            created_at=now,
            updated_at=now,
        )
        request_payload = {
            "plan_id": plan_id,
            "plan_digest": plan_digest,
            "accepted_confirmations": sorted(set(accepted_confirmations)),
        }
        result, created = self.store.begin_operation(
            plan,
            record,
            idempotency_key=idempotency_key,
            request_payload=request_payload,
            now=now,
            actual_revision=self.store.configuration_revision(),
        )
        if created:
            self.context.event_sink.emit(
                "operation.queued",
                {
                    "operation_id": result.id,
                    "plan_id": plan.id,
                    "kind": plan.kind.value,
                },
                operation_id=result.id,
            )
            if self.operation_queue is not None:
                self.operation_queue.enqueue(result.id)
        return result, created


def create_application(
    workspace: str | Path,
    *,
    ensure_layout: bool = True,
    registry: ComponentRegistry | None = None,
    release_trust_root: TrustStore | None = None,
) -> ManagerApplication:
    layout = WorkspaceLayout.from_value(workspace)
    if ensure_layout:
        layout.ensure_base_directories()
    store = ManagerStore(layout.database)
    store.prune_old_records()
    context = ManagerContext(layout=layout)
    application = ManagerApplication(
        context=context,
        store=store,
        registry=registry or builtin_registry(),
    )
    if release_trust_root is not None:
        application.configure_release_trust(release_trust_root)
    return application
