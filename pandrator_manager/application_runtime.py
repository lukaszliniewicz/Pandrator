"""Pandrator application exposure, start, stop and network changes."""

from __future__ import annotations

import logging
import sqlite3
import subprocess
import threading
from collections.abc import Collection
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

import requests

from .application import ManagerApplication
from .application_work import ApplicationWork
from .context import DirectStartSignal
from .control_files import is_loopback
from .errors import CancellationRequested, ManagerError
from .model_maintenance import operation_that_changes
from .models import (
    HealthState,
    ManagedProcessSpec,
    ManagedService,
)
from .network import (
    EndpointExposure,
    NetworkConfiguration,
    private_network_candidates,
    save_network_configuration,
)
from .processes import CommandRunner, CommandSpec
from .runtime_specs import (
    PANDRATOR_API_SERVICE,
    PANDRATOR_MCP_SERVICE,
    PANDRATOR_SERVICE_START_ORDER,
    PANDRATOR_SERVICE_STOP_ORDER,
    PANDRATOR_WORKER_SERVICES,
    application_pixi_environment,
    pandrator_runtime_specs,
)
from .state.store import RESTART_MEMORY, SERVICE_RESTARTED
from .supervisor import READ_WAIT_SECONDS, ProcessSupervisor

# How often the assistant server asks whether an installation has been changed.
MCP_RETRY_SECONDS = 5.0


def browser_handoff_url(
    response: requests.Response,
    browser_base_url: str,
) -> str:
    base_url = browser_base_url.rstrip("/")
    if response.status_code in {404, 405}:
        return f"{base_url}/"
    if response.status_code != 200:
        raise ManagerError(
            "application_launch_failed",
            "Pandrator is running, but the browser sign-in handoff was "
            f"rejected (HTTP {response.status_code}).",
            http_status=409,
        )
    try:
        payload = response.json()
        if isinstance(payload, dict) and payload.get("login_required") is True:
            return f"{base_url}/"
        token = str(payload["token"]).strip()
    except (KeyError, TypeError, ValueError) as error:
        raise ManagerError(
            "application_launch_failed",
            "Pandrator returned an invalid browser sign-in handoff.",
            http_status=409,
        ) from error
    if not token:
        raise ManagerError(
            "application_launch_failed",
            "Pandrator returned an invalid browser sign-in handoff.",
            http_status=409,
        )
    return f"{base_url}/#bootstrap={token}"


class ApplicationRuntime:
    """Controls the Pandrator application without the HTTP transport."""

    def __init__(
        self,
        application: ManagerApplication,
        supervisor: ProcessSupervisor,
        *,
        client_secret: str,
        manager_exposure: EndpointExposure,
        exposure: EndpointExposure | None = None,
        environment: dict[str, str] | None = None,
        shutdown_event: threading.Event | None = None,
        exclusive: threading.Lock | None = None,
    ) -> None:
        # The lock under which the API changes what runs.
        self.exclusive = exclusive if exclusive is not None else threading.Lock()
        self.application = application
        self.supervisor = supervisor
        self.client_secret = client_secret
        self.manager_exposure = manager_exposure
        self.exposure = exposure or EndpointExposure(port=8097)
        self.environment = environment
        self.shutdown_event = shutdown_event if shutdown_event is not None else threading.Event()
        self.work = ApplicationWork(supervisor, client_secret)
        self._mcp_asked: object | None = None

    @contextmanager
    def lifecycle(self, action: str):
        if not self.application.lifecycle_lock.acquire(blocking=False):
            raise ManagerError(
                "maintenance_in_progress",
                "The Manager is changing an installation at the moment. Try again when it has finished.",
                {"action": action},
                409,
            )
        try:
            # One that only downloads and unpacks leaves the programs alone.
            operation = operation_that_changes(self.application.store)
            if operation is not None:
                raise ManagerError(
                    "maintenance_in_progress",
                    "The Manager is changing an installation at the moment. Try again when it has finished.",
                    {
                        "action": action,
                        "active_operation_id": operation.id,
                        "active_operation_state": operation.state.value,
                    },
                    409,
                )
            yield
        finally:
            self.application.lifecycle_lock.release()

    def start_directly(
        self, service_id: str, action: str = "start", *, stoppable: bool = True
    ) -> ManagedService:
        signal = DirectStartSignal(self.shutdown_event)
        try:
            return getattr(self.supervisor, action)(
                service_id,
                cancellation=signal,
                stoppable=stoppable,
            )
        except CancellationRequested as error:
            raise RuntimeError("It was stopped before it had finished starting.") from error

    def emit_application_event(
        self,
        event_type: str,
        action: str,
        *,
        error: str | None = None,
    ) -> None:
        payload = {"action": action}
        if error:
            payload["error"] = str(error)
        self.application.context.event_sink.emit(
            event_type,
            payload,
            component_id="pandrator",
        )

    def snapshot(self) -> dict:
        try:
            state = self.application.inspect_component("pandrator").state.value
        except KeyError:  # A catalogue that does not offer Pandrator itself.
            state = "absent"
        services = {
            service.id: service
            for service in self.supervisor.snapshot(wait_seconds=READ_WAIT_SECONDS)
            if service.id
            in {
                PANDRATOR_API_SERVICE,
                PANDRATOR_MCP_SERVICE,
                *PANDRATOR_WORKER_SERVICES,
            }
        }
        api_service = services.get(PANDRATOR_API_SERVICE)
        mcp_service = services.get(PANDRATOR_MCP_SERVICE)
        worker_services = [services[key] for key in PANDRATOR_WORKER_SERVICES if key in services]
        installed = state in {"present", "degraded"}
        api_running = bool(api_service and api_service.process)
        worker_running = any(service.process is not None for service in worker_services)
        workers_ready = bool(worker_services) and all(
            service.process is not None for service in worker_services
        )
        mcp_running = bool(mcp_service and mcp_service.process)
        mcp_healthy = bool(
            mcp_running
            and mcp_service
            and mcp_service.health
            and mcp_service.health.state.value == "healthy"
        )
        healthy = bool(
            api_running
            and workers_ready
            and api_service
            and api_service.health
            and api_service.health.state.value == "healthy"
        )
        return {
            "installed": installed,
            "component_state": state,
            "running": api_running and worker_running,
            "worker_running": worker_running,
            "worker_capacity": {
                "configured": len(worker_services),
                "running": sum(service.process is not None for service in worker_services),
                "ready": workers_ready,
            },
            "healthy": healthy,
            "endpoint": api_service.endpoint if api_service else None,
            "mcp_available": mcp_service is not None,
            "mcp_running": mcp_running,
            "mcp_healthy": mcp_healthy,
            "mcp_endpoint": (
                f"{str(mcp_service.endpoint).rstrip('/')}/mcp"
                if mcp_service and mcp_service.endpoint
                else None
            ),
            "browser_url": self.exposure.browser_base_url,
            "services": self.service_entries(
                service
                for service in (api_service, mcp_service, *worker_services)
                if service is not None
            ),
        }

    def service_entries(self, services: Iterable[ManagedService]) -> list[dict]:
        restarts = self.application.store.latest_service_events(
            SERVICE_RESTARTED,
            since=datetime.now(timezone.utc) - RESTART_MEMORY,
        )
        entries = []
        for service in services:
            event = restarts.get(service.id)
            entries.append(
                {
                    **service.model_dump(mode="json"),
                    "last_unrequested_restart": (
                        {
                            "at": event.created_at.isoformat(),
                            "reason": str(event.payload.get("reason") or ""),
                        }
                        if event is not None
                        else None
                    ),
                }
            )
        return entries

    def ensure_application_installed(self) -> None:
        current = self.snapshot()
        if not current["installed"]:
            raise ManagerError(
                "application_not_installed",
                "Install Pandrator before starting it.",
                http_status=409,
            )
        if current["component_state"] == "degraded":
            raise ManagerError(
                "application_repair_required",
                "Pandrator is incomplete. Review a repair before starting it.",
                http_status=409,
            )

    def runtime_specs(self) -> tuple[ManagedProcessSpec, ...]:
        return pandrator_runtime_specs(
            self.application.context.layout,
            exposure=self.exposure,
            preferences={
                **self.application.pandrator_runtime_environment(),
                **(self.environment or {}),
            },
        )

    def stop_launched_from_old_configuration(self, selected: Collection[str]) -> list[str]:
        if not {PANDRATOR_API_SERVICE, *PANDRATOR_WORKER_SERVICES}.intersection(selected):
            return []
        running = {
            service.id
            for service in self.supervisor.snapshot()
            if service.process is not None and service.id in PANDRATOR_SERVICE_STOP_ORDER
        }
        current = {spec.service_id: spec for spec in self.runtime_specs()}
        if all(
            self.supervisor.spec(service_id) == current.get(service_id) for service_id in running
        ):
            return []
        self.work.pause(goes_on=True)
        for service_id in PANDRATOR_SERVICE_STOP_ORDER:
            if service_id not in running:
                continue
            try:
                self.supervisor.stop(service_id)
            except RuntimeError as error:
                raise ManagerError(
                    "runtime_action_failed",
                    str(error) or "The managed service action failed.",
                    {"service_id": service_id, "action": "stop"},
                    409,
                ) from error
        return [
            service_id
            for service_id in reversed(PANDRATOR_SERVICE_STOP_ORDER)
            if service_id in running
        ]

    def refresh_specs(self) -> None:
        application_service_ids = {
            PANDRATOR_API_SERVICE,
            PANDRATOR_MCP_SERVICE,
            *PANDRATOR_WORKER_SERVICES,
        }
        active = {
            service.id
            for service in self.supervisor.snapshot()
            if service.process is not None and service.id in application_service_ids
        }
        if active.intersection({PANDRATOR_API_SERVICE, *PANDRATOR_WORKER_SERVICES}):
            return
        if PANDRATOR_MCP_SERVICE in active:
            self.supervisor.stop(PANDRATOR_MCP_SERVICE)
        specifications = self.runtime_specs()
        missing = [
            specification.executable
            for specification in specifications
            if not Path(specification.executable).is_file()
        ]
        if missing:
            raise ManagerError(
                "application_runtime_missing",
                "Pandrator's private runtime is missing. Review a Pandrator repair to restore it.",
                {"missing": missing},
                409,
            )
        selected_ids = {specification.service_id for specification in specifications}
        for service_id in application_service_ids - selected_ids:
            if self.supervisor.spec(service_id) is not None:
                self.supervisor.unregister(service_id)
        for specification in specifications:
            self.supervisor.replace_spec(specification)

    def start_mcp_if_available(self, *, stoppable: bool = True) -> str | None:
        if self.supervisor.spec(PANDRATOR_MCP_SERVICE) is None:
            return None
        try:
            self.start_directly(PANDRATOR_MCP_SERVICE, stoppable=stoppable)
        except Exception as error:
            logging.exception("Pandrator MCP could not be started")
            self.emit_application_event(
                "application.mcp_start_failed",
                "start",
                error=str(error),
            )
            return str(error) or "Pandrator MCP could not be started."
        return None

    def start(self, *, with_mcp: bool = True) -> dict:
        with self.lifecycle("start"):
            self.emit_application_event("application.action_requested", "start")
            try:
                self.ensure_application_installed()
                self.refresh_specs()
                for service_id in PANDRATOR_WORKER_SERVICES:
                    if self.supervisor.spec(service_id) is not None:
                        self.start_directly(service_id)
            except Exception as error:
                self.emit_application_event(
                    "application.action_failed",
                    "start",
                    error=str(error),
                )
                if isinstance(error, ManagerError):
                    raise
                raise ManagerError(
                    "application_start_failed",
                    str(error) or "Pandrator could not be started.",
                    http_status=409,
                ) from error
            mcp_error = self.start_mcp_if_available() if with_mcp else None
            self.emit_application_event("application.started", "start", error=mcp_error)
            if self.environment is not None:
                self.environment.pop("PANDRATOR_OWNER_PASSWORD", None)
            return self.snapshot()

    def _stop_services(self) -> None:
        failures: list[str] = []
        for service_id in PANDRATOR_SERVICE_STOP_ORDER:
            if self.supervisor.spec(service_id) is None:
                continue
            try:
                self.supervisor.stop(service_id)
            except Exception as error:
                failures.append(f"{service_id}: {error}")
        if failures:
            raise RuntimeError("; ".join(failures))

    def stop(self, *, starts_again: bool = False) -> dict:
        with self.lifecycle("stop"):
            self.emit_application_event("application.action_requested", "stop")
            try:
                with self.work.paused(goes_on=starts_again):
                    self._stop_services()
            except Exception as error:
                self.emit_application_event(
                    "application.action_failed",
                    "stop",
                    error=str(error),
                )
                raise ManagerError(
                    "application_stop_failed",
                    str(error) or "Pandrator could not be stopped.",
                    http_status=409,
                ) from error
            self.emit_application_event("application.stopped", "stop")
            return self.snapshot()

    def restart(self) -> dict:
        with self.lifecycle("restart"):
            self.emit_application_event("application.action_requested", "restart")
            try:
                self.ensure_application_installed()
                with self.work.paused(goes_on=True):
                    self._stop_services()
                    self.refresh_specs()
                    for service_id in PANDRATOR_WORKER_SERVICES:
                        if self.supervisor.spec(service_id) is not None:
                            self.start_directly(service_id)
            except Exception as error:
                self.emit_application_event(
                    "application.action_failed",
                    "restart",
                    error=str(error),
                )
                if isinstance(error, ManagerError):
                    raise
                raise ManagerError(
                    "application_restart_failed",
                    str(error) or "Pandrator could not be restarted.",
                    http_status=409,
                ) from error
            mcp_error = self.start_mcp_if_available()
            self.emit_application_event("application.restarted", "restart", error=mcp_error)
            return self.snapshot()

    @staticmethod
    def _ready_to_open(current: dict) -> bool:
        slow = current["worker_capacity"]["ready"] and any(
            item.get("id") == PANDRATOR_API_SERVICE
            and (item.get("health") or {}).get("state") == HealthState.DEGRADED
            for item in current["services"]
        )
        return bool(current["running"] and (current["healthy"] or slow))

    def launch_url(self) -> str:
        current = self.snapshot()
        mcp_asked = None
        if not self._ready_to_open(current):
            # From now on somebody may ask for the MCP server to be stopped.
            mcp_asked = self._mcp_asked = object()
            with self.lifecycle("launch"):
                current = self.snapshot()
                if not self._ready_to_open(current):
                    current = self.start(with_mcp=False)
        # What runs is only opened, so this may happen beside an installation.
        try:
            return self._browser_url(current)
        finally:
            if mcp_asked is not None:
                self._start_mcp_afterwards(mcp_asked)

    def _start_mcp_afterwards(self, asked: object) -> None:
        """Start the optional MCP server without keeping a person from Pandrator."""

        def start() -> bool:
            """False while the Manager changes an installation."""

            # Held like any other change, so a stop that came first is seen.
            with self.exclusive:
                if self.shutdown_event.is_set() or self._mcp_asked is not asked:
                    return True
                try:
                    with self.lifecycle("start"):
                        if self.snapshot()["worker_running"]:
                            self.start_mcp_if_available()
                except Exception as error:
                    if getattr(error, "code", None) == "maintenance_in_progress":
                        return False
                    logging.warning("Pandrator MCP was not started.", exc_info=True)
            return True

        def run() -> None:
            while not start():
                self.shutdown_event.wait(MCP_RETRY_SECONDS)

        threading.Thread(target=run, name="pandrator-manager-mcp-start", daemon=True).start()

    def leave_mcp_stopped(self) -> None:
        """Somebody stops the MCP server: it does not start behind their back."""

        self._mcp_asked = None

    def _browser_url(self, current: dict) -> str:
        endpoint = str(current.get("endpoint") or "").rstrip("/")
        if not endpoint:
            raise ManagerError(
                "application_endpoint_missing",
                "Pandrator started without a browser endpoint.",
                http_status=409,
            )
        with requests.Session() as session:
            session.trust_env = False
            try:
                response = session.post(
                    f"{endpoint}/api/v1/auth/manager-browser-bootstrap",
                    headers={"Authorization": f"Bearer {self.client_secret}"},
                    timeout=(3, 10),
                )
                if response.status_code in {404, 405}:
                    response = session.post(
                        f"{endpoint}/api/v1/auth/manager-bootstrap",
                        headers={"Authorization": f"Bearer {self.client_secret}"},
                        timeout=(3, 10),
                    )
            except requests.RequestException as error:
                self.emit_application_event(
                    "application.action_failed",
                    "open",
                    error=str(error),
                )
                if not self.snapshot()["running"]:
                    raise ManagerError(
                        "application_changing",
                        "Pandrator is being updated or stopped at the moment. Try again shortly.",
                        http_status=409,
                    ) from error
                raise ManagerError(
                    "application_launch_failed",
                    "Pandrator is running, but the browser sign-in handoff failed.",
                    http_status=409,
                ) from error
        try:
            selected_url = browser_handoff_url(
                response,
                self.exposure.browser_base_url,
            )
        except ManagerError as error:
            self.emit_application_event(
                "application.action_failed",
                "open",
                error=error.message,
            )
            raise
        self.emit_application_event("application.launch_ready", "open")
        return selected_url

    def owner_authentication_initialized(self) -> bool:
        database = self.application.context.layout.data / "pandrator.sqlite3"
        if not database.is_file():
            return False
        try:
            with closing(
                sqlite3.connect(
                    f"{database.resolve(strict=True).as_uri()}?mode=ro",
                    uri=True,
                    timeout=2,
                )
            ) as connection:
                table = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='owner_account'"
                ).fetchone()
                if table is None:
                    return False
                row = connection.execute("SELECT COUNT(*) FROM owner_account").fetchone()
                return bool(row and int(row[0]) > 0)
        except (OSError, sqlite3.Error, ValueError):
            return False

    def network_snapshot(self, *, request_host_url: str | None = None) -> dict:
        manager_payload = self.manager_exposure.model_dump(mode="json")
        application_payload = self.exposure.model_dump(mode="json")
        manager_browser_url = (
            self.manager_exposure.browser_base_url
            if self.manager_exposure.remote_enabled
            else (request_host_url or self.manager_exposure.browser_base_url)
        )
        return {
            "manager": {
                **manager_payload,
                "browser_url": manager_browser_url,
                "remote_enabled": self.manager_exposure.remote_enabled,
            },
            "application": {
                **application_payload,
                "browser_url": self.exposure.browser_base_url,
                "private_network_candidates": private_network_candidates(
                    self.exposure.port or 8097
                ),
                "remote_enabled": self.exposure.remote_enabled,
                "owner_authentication_initialized": (self.owner_authentication_initialized()),
            },
        }

    def initialize_owner_password(self, password: str, *, replace: bool) -> None:
        specifications = pandrator_runtime_specs(
            self.application.context.layout,
            exposure=self.exposure,
            preferences=self.application.pandrator_runtime_environment(),
        )
        api_spec = next(
            specification
            for specification in specifications
            if specification.service_id == "pandrator.api"
        )
        try:
            command_index = api_spec.arguments.index("serve")
        except ValueError as error:
            raise ManagerError(
                "application_runtime_invalid",
                "Pandrator's private runtime does not expose its authentication command.",
                http_status=409,
            ) from error
        arguments = (
            *api_spec.arguments[:command_index],
            "auth",
            "init",
            *(("--replace",) if replace else ()),
        )
        try:
            CommandRunner(base_environment=self.application.context.environment).run(
                CommandSpec(
                    argv=(api_spec.executable, *arguments),
                    cwd=Path(api_spec.cwd) if api_spec.cwd else None,
                    env={
                        **application_pixi_environment(self.application.context.layout),
                        "PANDRATOR_OWNER_PASSWORD": password,
                    },
                    timeout_seconds=5 * 60,
                    label="initialize Pandrator owner authentication",
                )
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise ManagerError(
                "owner_authentication_failed",
                "Pandrator owner authentication could not be initialized.",
                http_status=409,
            ) from error

    def running_application_services(self) -> list[str]:
        running = {
            service.id for service in self.supervisor.snapshot() if service.process is not None
        }
        return [service_id for service_id in PANDRATOR_SERVICE_START_ORDER if service_id in running]

    def start_again(self, service_ids: list[str]) -> None:
        for service_id in service_ids:
            try:
                if service_id == PANDRATOR_MCP_SERVICE:
                    problem = self.start_mcp_if_available(stoppable=False)
                    if problem:
                        raise RuntimeError(problem)
                else:
                    self.start_directly(service_id, stoppable=False)
            except Exception as error:
                raise ManagerError(
                    "application_start_failed",
                    str(error) or "Pandrator could not be started.",
                    {"service_id": service_id},
                    409,
                ) from error
        if self.environment is not None:
            self.environment.pop("PANDRATOR_OWNER_PASSWORD", None)

    def network_change_state(self, *, was_running: bool, restarted: bool) -> str:
        if not was_running:
            return "Pandrator is not running."
        if restarted:
            return "Pandrator is running again with the previous network access."
        if self.running_application_services():
            return "Pandrator is only partly running now."
        return "Pandrator is not running now."

    def update_network(
        self,
        exposure: EndpointExposure,
        *,
        owner_password: str = "",
        replace_owner_password: bool | None = None,
        restart_if_running: bool,
        secure_transport: bool,
        remote_addr: str | None,
        request_host_url: str | None = None,
    ) -> dict:
        if exposure.port == 0:
            raise ManagerError(
                "application_port_required",
                "Pandrator requires a fixed application port.",
                http_status=422,
            )
        application_installed = bool(self.snapshot()["installed"])
        if exposure.remote_enabled and not application_installed:
            raise ManagerError(
                "application_not_installed",
                "Install Pandrator before enabling access from other devices.",
                http_status=409,
            )
        initialized = self.owner_authentication_initialized()
        if exposure.remote_enabled and not initialized and not owner_password:
            raise ManagerError(
                "owner_password_required",
                "Choose an owner password before exposing Pandrator to other devices.",
                http_status=422,
            )
        if owner_password and not secure_transport and not is_loopback(remote_addr):
            raise ManagerError(
                "secure_transport_required",
                "Set the owner password locally or through HTTPS; it must not "
                "be sent over plain remote HTTP.",
                http_status=409,
            )
        if exposure == self.exposure and not owner_password:
            return self.network_snapshot(request_host_url=request_host_url)
        running_before = self.running_application_services()
        was_running = bool(running_before)
        if was_running and not restart_if_running:
            raise ManagerError(
                "application_stop_required",
                "Stop Pandrator before changing its network access.",
                http_status=409,
            )
        if was_running:
            self.stop(starts_again=True)
        previous = self.exposure
        self.exposure = exposure
        try:
            if owner_password:
                self.initialize_owner_password(
                    owner_password,
                    replace=bool(replace_owner_password) or initialized,
                )
            save_network_configuration(
                self.application.context.layout,
                NetworkConfiguration(
                    manager=self.manager_exposure,
                    application=exposure,
                ),
            )
            if application_installed:
                self.refresh_specs()
            if was_running:
                self.start_again(running_before)
        except Exception as original:
            if was_running:
                try:
                    self.stop(starts_again=True)
                except Exception as error:
                    logging.exception("Could not stop Pandrator after a failed network change")
                    if PANDRATOR_API_SERVICE in self.running_application_services():
                        raise ManagerError(
                            "network_change_incomplete",
                            "Pandrator did not start completely with the new network "
                            "access, and could not be stopped. It still uses the new "
                            "access. Stop it, then choose the access you want.",
                            {"mode": exposure.mode.value},
                            409,
                        ) from error
            self.exposure = previous
            try:
                save_network_configuration(
                    self.application.context.layout,
                    NetworkConfiguration(
                        manager=self.manager_exposure,
                        application=previous,
                    ),
                )
            except Exception:
                logging.exception("Could not restore the previous network configuration")
            specs_restored = True
            if application_installed:
                try:
                    still_running = self.running_application_services()
                    for specification in self.runtime_specs():
                        if specification.service_id not in still_running:
                            self.supervisor.replace_spec(specification)
                except Exception:
                    specs_restored = False
                    logging.exception("Could not restore the previous Pandrator network spec")
            restarted = False
            if was_running and specs_restored:
                try:
                    self.start_again(running_before)
                    restarted = True
                except Exception:
                    logging.exception(
                        "Could not start Pandrator again after a failed network change"
                    )
            state = self.network_change_state(
                was_running=was_running,
                restarted=restarted,
            )
            if isinstance(original, ManagerError):
                code = original.code
                details = dict(original.details) if original.details else None
                status = original.http_status
                message = original.message
            else:
                logging.exception("Pandrator network change failed")
                code = "internal_error"
                details = None
                status = 500
                message = "The manager could not complete the request."
            if not message.rstrip().endswith("."):
                message = f"{message}."
            raise ManagerError(
                code,
                f"{message} {state}",
                details,
                status,
            ) from original
        self.application.context.event_sink.emit(
            "application.network_updated",
            {
                "mode": exposure.mode.value,
                "browser_url": exposure.browser_base_url,
            },
            component_id="pandrator",
        )
        return self.network_snapshot(request_host_url=request_host_url)
