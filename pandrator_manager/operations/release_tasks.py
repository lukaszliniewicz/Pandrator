"""Signed release task execution and rollback without per-instance state."""

from __future__ import annotations

import json
import shutil
import time
from datetime import datetime, timezone
from http.client import HTTPException
from typing import Any

from ..artifacts import ArtifactDownloader, ArtifactSpec, SafeExtractor
from ..errors import ManagerError
from ..failures import explain
from ..legacy_data import (
    legacy_data_inventory,
    reconcile_legacy_data,
    rollback_legacy_data,
)
from ..local_http import local_urlopen
from ..models import HealthState, ManagedProcessSpec, PreflightCheck, TaskSpec
from ..network import load_network_configuration
from ..preflight import HostPreflight
from ..releases.authority import ReleaseAuthority
from ..releases.bundles import release_cache_path, validate_release_bundle
from ..releases.handoff import (
    prepare_manager_handoff,
    rollback_prepared_manager_handoff,
)
from ..releases.models import ReleaseArtifact
from ..releases.slots import ReleaseSlotManager
from ..runtime_specs import (
    PANDRATOR_API_SERVICE,
    PANDRATOR_MCP_SERVICE,
    PANDRATOR_SERVICE_START_ORDER,
    PANDRATOR_SERVICE_STOP_ORDER,
    PANDRATOR_WORKER_SERVICE,
    PANDRATOR_WORKER_SERVICES,
    pandrator_runtime_specs,
)
from ..sizes import _approximate_size
from .contracts import OperationTaskContext, UnsupportedTask

# An upgrade that stops reporting progress for this long has failed.
READY_PROGRESS_TIMEOUT_SECONDS = 30 * 60
READY_POLL_SECONDS = 2.0
_READY_HEALTH_TIMEOUT_SECONDS = 5.0
_STARTUP_PHASE_TEXT = {
    "preparing": "Getting ready",
    "backup": "Backing up the library",
    "migrating": "Upgrading the library",
    "starting": "Starting Pandrator",
}


def _service_process_ended(execution: OperationTaskContext, service_id: str) -> bool:
    """Whether the supervisor says the service ended and will not start it again."""
    if not service_id:
        return False
    supervisor = getattr(execution, "supervisor", None)
    if supervisor is None:
        return False
    status_query = getattr(supervisor, "service_process_status", None)
    if callable(status_query):
        try:
            status = status_query(service_id)
        except Exception:
            status = None
        if isinstance(status, str):
            return status == "ended"
    try:
        snapshots = supervisor.snapshot()
    except Exception:
        return False
    service = next(
        (item for item in snapshots if getattr(item, "id", None) == service_id),
        None,
    )
    if service is None or service.process is not None:
        return False
    if not service.desired_running:
        return True
    health = service.health
    return health is not None and health.state == HealthState.FAILED


def _read_health(url: str) -> dict[str, Any] | None:
    try:
        with local_urlopen(url, timeout=_READY_HEALTH_TIMEOUT_SECONDS) as response:
            if not 200 <= int(response.status) < 300:
                return None
            payload = json.loads(response.read().decode("utf-8"))
    except (OSError, HTTPException, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _report_startup(execution: OperationTaskContext, startup: dict[str, Any]) -> None:
    phase = str(startup.get("phase") or "")
    text = _STARTUP_PHASE_TEXT.get(phase)
    if text is None:
        return
    index = startup.get("step_index")
    count = startup.get("step_count")
    if phase == "migrating" and isinstance(index, int) and isinstance(count, int) and count > 0:
        text += f", step {index} of {count}"
    execution.report_progress(None, text)


def wait_for_application_ready(
    execution: OperationTaskContext,
    spec: ManagedProcessSpec,
    *,
    progress_timeout_seconds: float | None = None,
    poll_seconds: float | None = None,
    monotonic=None,
    sleep=None,
    fetch=None,
) -> None:
    """Wait until a release activation's library upgrade has finished.

    Ordinary starts keep the fast health contract. Only a release activation
    follows ``startup.phase`` and ``startup.step``: a large library may take
    longer than any fixed limit, so the wait fails only after a long time
    without progress, and any change of phase or step starts that time again.
    A server whose health has no ``startup`` object counts as ready when it
    answers, as earlier versions do.
    """
    url = spec.readiness.url
    if not url:
        return
    timeout = (
        READY_PROGRESS_TIMEOUT_SECONDS
        if progress_timeout_seconds is None
        else progress_timeout_seconds
    )
    poll_interval = READY_POLL_SECONDS if poll_seconds is None else poll_seconds
    clock = monotonic or time.monotonic
    pause = sleep or time.sleep
    read = fetch or _read_health
    last_progress = clock()
    progress_key: tuple[str, object] | None = None
    service_id = str(getattr(spec, "service_id", "") or "")
    while True:
        execution.check_cancelled()
        if _service_process_ended(execution, service_id):
            raise RuntimeError(
                "Pandrator's process ended while it was upgrading the library "
                "and was not started again."
            )
        payload = read(url)
        now = clock()
        if isinstance(payload, dict):
            if payload.get("ready") is True:
                return
            startup = payload.get("startup")
            if not isinstance(startup, dict):
                return
            phase = str(startup.get("phase") or "")
            if phase == "failed" or payload.get("migration") == "failed":
                error = startup.get("error")
                raise RuntimeError(
                    str(error)
                    if isinstance(error, str) and error.strip()
                    else "Pandrator could not upgrade its library."
                )
            step = startup.get("step")
            key = (phase, step)
            if key != progress_key:
                progress_key = key
                last_progress = now
            _report_startup(execution, startup)
        if clock() - last_progress >= timeout:
            raise RuntimeError(
                "Pandrator stopped reporting progress while upgrading its library."
            )
        pause(poll_interval)


def _record_activation_failed_start(
    execution: OperationTaskContext,
    error: Exception,
) -> None:
    explained = explain(error, folder=execution.context.layout.root)
    payload: dict[str, object] = {
        "code": (
            error.code if isinstance(error, ManagerError) else type(error).__name__.lower()
        ),
        "message": str(error)[:2000],
        "retry": True,
    }
    if explained is not None:
        payload["explanation"] = explained.explanation
        payload["retry"] = explained.retry
    operation = execution.operation
    operation.recovery = {**operation.recovery, "failed_start": payload}
    operation.updated_at = datetime.fromtimestamp(
        execution.context.clock.time(), timezone.utc
    )
    execution.store.update_operation(operation)


class ReleaseTasks:
    """Stateless signed-release task methods used by the filesystem handler."""

    @staticmethod
    def _release_runtime_specs(
        execution: OperationTaskContext,
    ) -> tuple[ManagedProcessSpec, ...]:
        exposure = load_network_configuration(
            execution.context.layout,
            environment=execution.context.environment,
        ).application
        return pandrator_runtime_specs(
            execution.context.layout,
            exposure=exposure,
            preferences={
                key: value
                for key, value in execution.context.environment.items()
                if key == "PANDRATOR_WORKER_COUNT"
            },
        )

    @staticmethod
    def _authority(execution: OperationTaskContext) -> ReleaseAuthority:
        if execution.release_authority is None:
            raise UnsupportedTask(
                "Signed release operations are unavailable in this manager process."
            )
        return execution.release_authority

    @staticmethod
    def _release_artifact(value: object) -> ReleaseArtifact:
        try:
            return ReleaseArtifact.model_validate(value)
        except Exception as error:
            raise ManagerError(
                "invalid_release_operation",
                "The persisted release artifact contract is invalid.",
                {"reason": str(error)},
                500,
            ) from error

    @staticmethod
    def _prior(
        execution: OperationTaskContext,
        task_id: str,
    ) -> dict:
        try:
            return execution.prior_results[task_id]
        except KeyError:
            raise RuntimeError(f"Missing successful prerequisite result: {task_id}") from None

    def _execute_verify_release(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> dict:
        execution.check_cancelled()
        manifest_value = task.inputs.get("manifest")
        if not isinstance(manifest_value, dict):
            raise ManagerError(
                "invalid_release_operation",
                "The persisted release operation has no signed manifest.",
                http_status=500,
            )
        release = self._authority(execution).verify(manifest_value)
        planned_artifact = self._release_artifact(task.inputs.get("artifact"))
        if planned_artifact.model_dump(mode="json") != release.artifact.model_dump(mode="json"):
            raise ManagerError(
                "release_plan_changed",
                "The host artifact selected during execution differs from "
                "the reviewed release plan.",
                http_status=409,
            )
        checks = list(
            HostPreflight(
                execution.context,
                execution.registry,
            ).evaluate(
                desired={},
                tasks=execution.plan.tasks,
            )
        )
        if bool(task.inputs.get("offline")):
            spec = ArtifactSpec(
                url=release.artifact.url,
                sha256=release.artifact.sha256,
                size_bytes=release.artifact.size_bytes,
                filename=release.artifact.filename,
            )
            cached = release_cache_path(
                execution.context.layout,
                release.artifact,
            )
            available = ArtifactDownloader.matches(cached, spec)
            checks.append(
                PreflightCheck(
                    code="release.offline_cache",
                    status="pass" if available else "error",
                    message=(
                        "The exact signed artifact is available in the local cache."
                        if available
                        else "Offline release activation requires the exact "
                        "signed artifact in the local cache."
                    ),
                    details={"path": str(cached)},
                )
            )
        selected_checks = tuple(checks)
        HostPreflight.require_success(selected_checks)
        return {
            "product": release.manifest.payload.product,
            "channel": release.manifest.payload.channel,
            "version": release.manifest.payload.version,
            "sequence": release.manifest.payload.sequence,
            "manifest_digest": release.manifest.digest,
            "verified_key_ids": list(release.manifest.verified_key_ids),
            "artifact": release.artifact.model_dump(mode="json"),
            "checks": [check.model_dump(mode="json") for check in selected_checks],
        }

    def _execute_download_release(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> dict:
        execution.check_cancelled()
        artifact = self._release_artifact(task.inputs.get("artifact"))
        specification = ArtifactSpec(
            url=artifact.url,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            filename=artifact.filename,
        )
        destination = release_cache_path(
            execution.context.layout,
            artifact,
        )
        def progress(written: int, declared: int | None) -> None:
            whole = declared or artifact.size_bytes
            fraction = min(written / whole, 1.0) if whole else None
            execution.report_progress(
                fraction,
                f"{task.label}: {_approximate_size(written)} of "
                f"{_approximate_size(whole or 0)}",
            )

        selected = ArtifactDownloader(
            cancellation=execution.cancellation,
            environment=execution.context.environment,
            on_progress=progress,
        ).download_with_result(
            specification,
            destination,
            offline=bool(task.inputs.get("offline")),
        )
        return {
            "artifact_path": str(selected.path),
            "artifact": artifact.model_dump(mode="json"),
            "cache_reused": selected.cache_reused,
        }

    def _execute_stage_release(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> dict:
        execution.check_cancelled()
        artifact = self._release_artifact(task.inputs.get("artifact"))
        download = self._prior(execution, "release:download")
        source = execution.context.layout.require_within(
            str(download.get("artifact_path") or ""),
            roots=(execution.context.layout.cache,),
        )
        specification = ArtifactSpec(
            url=artifact.url,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            filename=artifact.filename,
        )
        if not ArtifactDownloader.matches(source, specification):
            raise ManagerError(
                "release_cache_corrupt",
                "The cached release artifact no longer matches its signed digest.",
                {"path": str(source)},
                409,
            )
        product = str(task.inputs.get("product") or "")
        version = str(task.inputs.get("version") or "")
        target = execution.context.layout.staging / execution.operation.id / "release" / "bundle"
        target = execution.context.layout.require_within(
            target,
            roots=(execution.context.layout.staging,),
        )
        if target.is_dir():
            try:
                validated = validate_release_bundle(
                    target,
                    product=product,
                    version=version,
                )
            except ManagerError:
                shutil.rmtree(target)
            else:
                return {
                    "staged_path": str(validated.root),
                    "application_root": str(validated.application_root),
                    "python": str(validated.python),
                    "bundle": validated.metadata.model_dump(mode="json"),
                    "reused": True,
                }
        target.parent.mkdir(parents=True, exist_ok=True)
        SafeExtractor().extract(source, target)
        execution.check_cancelled()
        validated = validate_release_bundle(
            target,
            product=product,
            version=version,
        )
        return {
            "staged_path": str(validated.root),
            "application_root": str(validated.application_root),
            "python": str(validated.python),
            "bundle": validated.metadata.model_dump(mode="json"),
            "reused": False,
        }

    def _execute_stop_application_release(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> dict:
        del task
        if execution.supervisor is None:
            raise UnsupportedTask("Application release activation requires the process supervisor.")
        snapshots = {service.id: service for service in execution.supervisor.snapshot()}
        services: dict[str, dict] = {}
        for service_id in PANDRATOR_SERVICE_STOP_ORDER:
            snapshot = snapshots.get(service_id)
            spec = execution.supervisor.spec(service_id)
            if snapshot is None and spec is None:
                continue
            services[service_id] = {
                "was_running": bool(snapshot is not None and snapshot.process is not None),
                "desired_running": bool(snapshot is not None and snapshot.desired_running),
                "spec": (spec.model_dump(mode="json") if spec is not None else None),
            }
            if snapshot is not None and (snapshot.process is not None or snapshot.desired_running):
                execution.supervisor.stop(service_id)
        return {"services": services}

    def _execute_reconcile_legacy_data(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> dict:
        execution.check_cancelled()
        inventory = legacy_data_inventory(execution.context.layout)
        reviewed = task.inputs.get("inventory")
        if not isinstance(reviewed, dict) or inventory.as_dict() != reviewed:
            raise ManagerError(
                "legacy_data_changed",
                "Legacy data changed after the operation plan was reviewed.",
                {
                    "reviewed": reviewed if isinstance(reviewed, dict) else {},
                    "current": inventory.as_dict(),
                },
                409,
            )
        result = reconcile_legacy_data(
            execution.context.layout,
            inventory=inventory,
        )
        execution.check_cancelled()
        return result

    def _rollback_reconcile_legacy_data(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
        result: dict,
    ) -> None:
        del task
        slots = ReleaseSlotManager(execution.context.layout, execution.store)
        activation = execution.prior_results.get("release:activate", {})
        journal = (
            activation.get("journal")
            if isinstance(activation, dict) and isinstance(activation.get("journal"), dict)
            else None
        )
        if slots.activation_keeps_upgrade(
            operation_id=execution.operation.id,
            product="pandrator",
            result=journal,
        ):
            # The upgraded library was kept, so its reconciled data stays too.
            return
        rollback_legacy_data(execution.context.layout, result)

    def _rollback_stop_application_release(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
        result: dict,
    ) -> None:
        del task
        if execution.supervisor is None:
            return
        raw_services: object = result.get("services")
        services: dict[str, Any] = raw_services if isinstance(raw_services, dict) else {}
        for service_id in PANDRATOR_SERVICE_START_ORDER:
            previous = services.get(service_id)
            if not isinstance(previous, dict):
                continue
            if service_id == PANDRATOR_MCP_SERVICE:
                if not previous.get("was_running"):
                    continue
                primary = services.get(PANDRATOR_WORKER_SERVICE)
                if not isinstance(primary, dict) or not primary.get("was_running"):
                    execution.context.event_sink.emit(
                        "application.mcp_start_failed",
                        {"error": "Pandrator MCP was not restored because its primary worker was stopped.",
                         "action": "release-rollback"},
                        component_id="pandrator",
                        operation_id=execution.operation.id,
                        service_id=PANDRATOR_MCP_SERVICE,
                    )
                    continue
            if previous.get("was_running") or (
                service_id not in PANDRATOR_WORKER_SERVICES and previous.get("desired_running")
            ):
                execution.supervisor.start(service_id, stoppable=False)

    def _execute_activate_application_release(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> dict:
        if execution.supervisor is None:
            raise UnsupportedTask("Application release activation requires the process supervisor.")
        manifest_value = task.inputs.get("manifest")
        if not isinstance(manifest_value, dict):
            raise ManagerError(
                "invalid_release_operation",
                "The persisted release operation has no signed manifest.",
                http_status=500,
            )
        release = self._authority(execution).verify(
            manifest_value,
            expected_product="pandrator",
        )
        artifact = self._release_artifact(task.inputs.get("artifact"))
        if artifact.model_dump(mode="json") != release.artifact.model_dump(mode="json"):
            raise ManagerError(
                "release_plan_changed",
                "The activation artifact differs from the reviewed release plan.",
                http_status=409,
            )
        stage = self._prior(execution, "release:stage")
        staged = execution.context.layout.require_within(
            str(stage.get("staged_path") or ""),
            roots=(execution.context.layout.staging,),
        )
        database = execution.context.layout.data / "pandrator.sqlite3"
        slots = ReleaseSlotManager(
            execution.context.layout,
            execution.store,
        )
        journal = slots.prepare_activation(
            release.manifest,
            staged,
            operation_id=execution.operation.id,
            database=database,
        )
        destination = execution.context.layout.require_within(
            str(journal["destination"]),
            roots=(execution.context.layout.app_versions,),
        )
        validated = validate_release_bundle(
            destination,
            product="pandrator",
            version=release.manifest.payload.version,
        )
        new_specs = {
            spec.service_id: spec for spec in self._release_runtime_specs(execution)
        }
        if not {PANDRATOR_API_SERVICE, PANDRATOR_WORKER_SERVICE}.issubset(new_specs):
            raise RuntimeError("The activated application did not produce its required services.")
        for service_id in PANDRATOR_SERVICE_STOP_ORDER:
            if service_id not in new_specs and execution.supervisor.spec(service_id) is not None:
                execution.supervisor.unregister(service_id)
        for service_id in PANDRATOR_SERVICE_START_ORDER:
            if service_id in new_specs:
                execution.supervisor.replace_spec(new_specs[service_id])

        stopped = self._prior(
            execution,
            "release:stop-application",
        ).get("services")
        previous_services = stopped if isinstance(stopped, dict) else {}
        requested_running = bool(task.inputs.get("start_after_activation"))
        keep_workers = {
            key: requested_running or bool(
                isinstance(previous_services.get(key), dict)
                and previous_services[key].get("was_running")
            )
            for key in PANDRATOR_WORKER_SERVICES if key in new_specs
        }
        keep_api = (
            any(keep_workers.values())
            or requested_running
            or any(
                bool(
                    isinstance(value, dict)
                    and (value.get("was_running") or value.get("desired_running"))
                )
                for key, value in previous_services.items()
                if key == PANDRATOR_API_SERVICE
            )
        )
        prior_mcp = previous_services.get(PANDRATOR_MCP_SERVICE)
        prior_mcp_running = bool(isinstance(prior_mcp, dict) and prior_mcp.get("was_running"))
        keep_primary = keep_workers.get(PANDRATOR_WORKER_SERVICE, False)
        keep_mcp = PANDRATOR_MCP_SERVICE in new_specs and (
            requested_running or (prior_mcp_running and keep_primary)
        )

        # Starting the new API both applies its idempotent database migrations
        # and proves the fixed service/protocol/version health contract. For a
        # release activation, wait for the library upgrade itself before any
        # worker starts, so a failed upgrade rolls the update back.
        api = execution.supervisor.start(PANDRATOR_API_SERVICE, stoppable=False)
        wait_for_application_ready(execution, new_specs[PANDRATOR_API_SERVICE])
        started_workers: set[str] = set()
        mcp_started = False
        mcp_error = None
        start_error: str | None = None
        try:
            for service_id, keep_running in keep_workers.items():
                if keep_running:
                    execution.supervisor.start(service_id, stoppable=False)
                    started_workers.add(service_id)
            if prior_mcp_running and not keep_primary and not requested_running:
                mcp_error = "Pandrator MCP was not restored because its primary worker was stopped."
                execution.context.event_sink.emit(
                    "application.mcp_start_failed",
                    {"error": mcp_error, "action": "release-activate"},
                    component_id="pandrator",
                    operation_id=execution.operation.id,
                    service_id=PANDRATOR_MCP_SERVICE,
                )
            if keep_mcp:
                try:
                    execution.supervisor.start(PANDRATOR_MCP_SERVICE, stoppable=False)
                    mcp_started = True
                except Exception as error:
                    mcp_error = str(error) or "Pandrator MCP could not be started."
                    execution.context.event_sink.emit(
                        "application.mcp_start_failed",
                        {"error": mcp_error, "action": "release-activate"},
                        component_id="pandrator",
                        operation_id=execution.operation.id,
                        service_id=PANDRATOR_MCP_SERVICE,
                    )
            if not keep_api:
                execution.supervisor.stop(PANDRATOR_API_SERVICE)
        except Exception as error:
            # The library is already upgraded. The old release could not open
            # it, so report what failed to start and keep the new release.
            start_error = str(error) or "Pandrator did not finish starting."
            _record_activation_failed_start(execution, error)
        ownership = {
            "path": str(execution.context.layout.root / "app"),
            "owner_kind": "release",
            "owner_id": "pandrator",
            "evidence": {
                "operation_id": execution.operation.id,
                "version": release.manifest.payload.version,
                "sequence": release.manifest.payload.sequence,
                "manifest_digest": release.manifest.digest,
            },
        }
        release_activation = {
            "product": "pandrator",
            "channel": release.manifest.payload.channel,
            "version": release.manifest.payload.version,
            "sequence": release.manifest.payload.sequence,
            "manifest_digest": release.manifest.digest,
            "slot_path": str(validated.root),
            "envelope": release.envelope,
            "artifact": release.artifact.model_dump(mode="json"),
            "verified_key_ids": list(release.manifest.verified_key_ids),
        }
        return {
            "journal": journal,
            "active_path": str(validated.root),
            "api_health": (api.health.model_dump(mode="json") if api.health is not None else None),
            "kept_running": {
                PANDRATOR_API_SERVICE: keep_api,
                PANDRATOR_MCP_SERVICE: mcp_started,
                **{
                    service_id: service_id in started_workers
                    for service_id in keep_workers
                },
            },
            "mcp_error": mcp_error,
            "start_error": start_error,
            "library_upgraded": True,
            "ownership": ownership,
            "release_activation": release_activation,
        }

    def _rollback_activate_application_release(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
        result: dict,
    ) -> None:
        del task
        slots = ReleaseSlotManager(execution.context.layout, execution.store)
        journal = result.get("journal")
        if not isinstance(journal, dict):
            journal = None
        if (
            not journal
            and not slots.activation_journal(
                execution.operation.id,
                "pandrator",
            ).is_file()
        ):
            return
        if slots.activation_keeps_upgrade(
            operation_id=execution.operation.id,
            product="pandrator",
            result=journal,
        ):
            # The library upgrade succeeded; the new release stays. Anything
            # that failed after it is reported, not rolled back.
            return
        supervisor = execution.supervisor
        if supervisor is not None:
            snapshots = {service.id: service for service in supervisor.snapshot()}
            for service_id in PANDRATOR_SERVICE_STOP_ORDER:
                selected = snapshots.get(service_id)
                if selected is not None and (
                    selected.process is not None or selected.desired_running
                ):
                    supervisor.stop(service_id)
        rolled_back = slots.rollback_activation(
            operation_id=execution.operation.id,
            product="pandrator",
            result=journal,
        )
        if not rolled_back:
            return
        if supervisor is None:
            return
        stopped_result = execution.prior_results.get(
            "release:stop-application",
            {},
        )
        raw_previous_services: object = stopped_result.get("services")
        previous_services: dict[str, Any] = (
            raw_previous_services if isinstance(raw_previous_services, dict) else {}
        )
        for service_id in PANDRATOR_SERVICE_STOP_ORDER:
            current = supervisor.spec(service_id)
            if current is not None:
                supervisor.unregister(service_id)
        for service_id in PANDRATOR_SERVICE_START_ORDER:
            previous = previous_services.get(service_id)
            serialized = previous.get("spec") if isinstance(previous, dict) else None
            if isinstance(serialized, dict):
                supervisor.register(ManagedProcessSpec.model_validate(serialized))

    def _execute_prepare_manager_handoff(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> dict:
        manifest_value = task.inputs.get("manifest")
        if not isinstance(manifest_value, dict):
            raise ManagerError(
                "invalid_release_operation",
                "The persisted manager release has no signed manifest.",
                http_status=500,
            )
        release = self._authority(execution).verify(
            manifest_value,
            expected_product="pandrator-manager",
        )
        artifact = self._release_artifact(task.inputs.get("artifact"))
        if artifact.model_dump(mode="json") != release.artifact.model_dump(mode="json"):
            raise ManagerError(
                "release_plan_changed",
                "The manager handoff artifact differs from the reviewed plan.",
                http_status=409,
            )
        stage = self._prior(execution, "release:stage")
        staged = execution.context.layout.require_within(
            str(stage.get("staged_path") or ""),
            roots=(execution.context.layout.staging,),
        )
        return prepare_manager_handoff(
            layout=execution.context.layout,
            store=execution.store,
            operation_id=execution.operation.id,
            expected_revision=execution.plan.expected_revision,
            release=release,
            staged_directory=staged,
        )

    def _rollback_prepare_manager_handoff(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
        result: dict,
    ) -> None:
        del task
        rollback_prepared_manager_handoff(
            layout=execution.context.layout,
            operation_id=execution.operation.id,
            result=result,
        )
