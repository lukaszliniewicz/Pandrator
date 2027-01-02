"""Typed local client with descriptor and process-identity validation."""

from __future__ import annotations

import contextlib
import copy
import hmac
import ipaddress
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlsplit

import requests
from packaging.version import InvalidVersion, Version
from pydantic import BaseModel, ValidationError

from .auth import read_client_secret
from .context import WorkspaceLayout
from .control_files import detached_process_options, is_loopback
from .desktop import host_process_environment
from .environments.temporary import (
    claim_process_temporary,
    discard_process_temporary,
    packaged_process_environment,
)
from .instance_lock import manager_holds_lock, manager_process
from .launcher_runtime import (
    LauncherRuntime,
    current_runtime_executable,
    installed_launcher,
    runtime_command,
)
from .log_files import rotate_log
from .models import (
    TERMINAL_OPERATION_STATES,
    ConnectionDescriptor,
    DesiredComponentState,
    DoctorReport,
    OperationKind,
    OperationPlan,
    OperationRecord,
    ProcessIdentity,
)
from .processes.identity import (
    IdentityInspectionFailed,
    IdentityMismatch,
    validate_identity,
)
from .redaction import DiagnosticRedactor
from .releases.bundles import active_manager_bundle
from .releases.handoff import (
    handoff_operation_waiting,
    manager_handoff_is_waiting,
    pending_handoffs,
    staged_manager_helper,
)
from .uninstall import (
    clear_uninstall_status,
    pending_uninstalls,
    read_uninstall_status,
    uninstall_control_root,
    uninstall_helper_command,
    uninstall_helper_running,
    uninstall_statuses,
)
from .user_scope import start_in_own_scope

_Answer = TypeVar("_Answer", bound=BaseModel)


def read_answer(model: type[_Answer], payload: Any) -> _Answer:
    """Read what the Manager answered, without what only a newer one says.

    The Manager updates itself; a client that came with an assistant or that
    is still open stays older until it is updated or started again.
    """

    try:
        return model.model_validate(payload)
    except ValidationError as error:
        unknown = [item["loc"] for item in error.errors() if item["type"] == "extra_forbidden"]
        if not unknown:
            raise
    known = copy.deepcopy(payload)
    for *parents, name in unknown:
        holder = known
        for step in parents:
            holder = holder[step]
        del holder[name]
    return model.model_validate(known)


def _is_newer(version: str | None, than: str | None) -> bool:
    try:
        return Version(version or "") > Version(than or "")
    except InvalidVersion:
        return False


class ManagerUnavailable(RuntimeError):
    pass


class ProductUninstalled(ManagerUnavailable):
    def __init__(self, status: dict):
        super().__init__("Pandrator has been uninstalled from this workspace.")
        self.status = status


class ManagerApiError(RuntimeError):
    def __init__(self, status_code: int, payload: dict):
        error = payload.get("error") if isinstance(payload, dict) else None
        message = (
            error.get("message")
            if isinstance(error, dict)
            else f"Manager request failed with HTTP {status_code}."
        )
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload
        details = error.get("details") if isinstance(error, dict) else None
        self.details: dict = details if isinstance(details, dict) else {}


class ManagerClient:
    def __init__(
        self,
        layout: WorkspaceLayout,
        descriptor: ConnectionDescriptor,
        secret: str,
        *,
        session: requests.Session | None = None,
    ) -> None:
        self.layout = layout
        self.descriptor = descriptor
        self.secret = secret
        self._start_mark: str | None = None
        self.session = session or requests.Session()
        self.session.trust_env = False

    @classmethod
    def discover(cls, workspace: str | Path) -> "ManagerClient":
        layout = WorkspaceLayout.from_value(workspace)
        try:
            descriptor = ConnectionDescriptor.model_validate_json(
                layout.descriptor.read_text(encoding="utf-8")
            )
        except (OSError, ValueError) as error:
            raise ManagerUnavailable("Manager connection descriptor is unavailable.") from error
        if Path(descriptor.workspace).resolve(strict=False) != layout.workspace:
            raise ManagerUnavailable("Manager descriptor belongs to another workspace.")
        parsed = urlsplit(descriptor.base_url)
        try:
            host = str(parsed.hostname or "").split("%", 1)[0]
            ipaddress.ip_address(host)
            port = parsed.port
        except ValueError as error:
            raise ManagerUnavailable("Manager descriptor contains an unsafe endpoint.") from error
        if (
            parsed.scheme != "http"
            or port is None
            or parsed.username
            or parsed.password
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
            or not is_loopback(host)
        ):
            raise ManagerUnavailable("Manager descriptor contains an unsafe endpoint.")
        try:
            process, mark = manager_process(layout, descriptor)
        except (IdentityMismatch, IdentityInspectionFailed) as error:
            raise ManagerUnavailable("Manager process identity is invalid.") from error
        if process is None:
            raise ManagerUnavailable("Manager process is not running.")
        try:
            secret = read_client_secret(layout.credential)
        except (OSError, RuntimeError) as error:
            raise ManagerUnavailable("Manager client credential is unavailable.") from error
        client = cls(layout, descriptor, secret)
        # The record with the mark goes with the Manager, so it is kept here.
        client._start_mark = mark
        return client

    @classmethod
    def ensure_running(
        cls,
        workspace: str | Path,
        *,
        timeout_seconds: float = 30,
        reinstall: bool = False,
        own_scope: bool = False,
    ) -> "ManagerClient":
        """Connect to the Manager, and start it if it does not run.

        After an uninstall only ``reinstall`` starts it again. What Windows
        held back then keeps its record, so that it is still cleared later.
        With ``own_scope`` it does not end with the unit of this process.
        """

        layout = WorkspaceLayout.from_value(workspace)
        cls._resume_pending_uninstall(
            layout,
            timeout_seconds=timeout_seconds,
        )
        if not reinstall and not layout.database.is_file():
            completed = next(
                (
                    clear_uninstall_status(
                        layout,
                        str(status.get("operation_id") or ""),
                    )
                    or status
                    for status in uninstall_statuses(layout)
                    if str(status.get("status") or "").startswith("succeeded")
                ),
                None,
            )
            if completed is not None:
                raise ProductUninstalled(completed)
        try:
            client = cls.discover(workspace)
            client.status()
            if not client.recovery_page_ready():
                # A running Manager whose unpacked files are gone cannot serve
                # its pages, but it may still be installing something.
                if not cls._idle(client) or not client._stop_when_idle():
                    return client
                raise ManagerUnavailable("Manager page is unavailable.")
            return client
        except (
            ManagerUnavailable,
            ManagerApiError,
            requests.RequestException,
            OSError,
        ):
            pass
        if own_scope:
            started = cls.start_daemon(workspace, own_scope=True)
        else:
            started = cls.start_daemon(workspace)
        deadline = time.monotonic() + timeout_seconds
        last_error: Exception | None = None
        ended = False
        while time.monotonic() < deadline:
            if not ended and isinstance(started.poll(), int):
                # It may have given way to one that is starting, which holds the lock.
                ended = True
                if not manager_holds_lock(layout):
                    deadline = min(deadline, time.monotonic() + 5)
            try:
                client = cls.discover(workspace)
                client.status()
                if not client.recovery_page_ready():
                    if not cls._idle(client):
                        return client
                    raise ManagerUnavailable("Manager page is unavailable.")
                return client
            except (
                ManagerUnavailable,
                ManagerApiError,
                requests.RequestException,
                OSError,
            ) as error:
                last_error = error
                time.sleep(0.1)
        raise ManagerUnavailable(
            f"Manager did not become ready: {last_error or 'timeout'}{cls._launch_messages(layout)}"
        )

    @staticmethod
    def _launch_messages(layout: WorkspaceLayout) -> str:
        """The last lines the starting Manager wrote, without keys and names."""

        path = layout.logs / "manager-launch.log"
        try:
            with path.open("rb") as handle:
                handle.seek(max(0, path.stat().st_size - 4096))
                text = handle.read().decode("utf-8", errors="replace")
        except OSError:
            return ""
        redactor = DiagnosticRedactor(layout.workspace)
        lines = [line.strip() for line in redactor.text(text).splitlines() if line.strip()]
        if not lines:
            return ""
        return f"\nThe last messages in {path}:\n" + "\n".join(lines[-4:])

    @classmethod
    def _idle(cls, client: "ManagerClient") -> bool:
        """Whether nothing runs in a Manager; one that does not say is busy."""

        try:
            return cls._active_operation(client) is None
        except (
            ManagerUnavailable,
            ManagerApiError,
            requests.RequestException,
            OSError,
        ):
            return False

    def _stop_when_idle(self) -> bool:
        """End this Manager unless it has begun something; whether it has ended."""

        with contextlib.suppress(
            ManagerUnavailable,
            requests.RequestException,
            OSError,
        ):
            try:
                self.stop_manager(only_when_idle=True)
            except ManagerApiError as error:
                if error.status_code == 409:
                    return False
        return self._wait_for_shutdown_confirmation(timeout_seconds=30)

    @staticmethod
    def _active_operation(client: "ManagerClient") -> dict | None:
        """The first operation still running on a Manager, if one is."""

        finished = {state.value for state in TERMINAL_OPERATION_STATES}
        operations = client.request("GET", "/v1/operations").json()["items"]
        return next(
            (operation for operation in operations if operation.get("state") not in finished),
            None,
        )

    @classmethod
    def stop_older(cls, workspace: str | Path, *, than: str) -> str | None:
        """Stop a running Manager older than ``than``, so that the new one starts.

        Pandrator and the other services keep running, and the next Manager
        takes them over. Returns why an older one was left alone.
        """
        try:
            client = cls.discover(workspace)
        except (ManagerUnavailable, ManagerApiError, requests.RequestException):
            return None
        running = client.descriptor.manager_version
        if not _is_newer(than, running):
            return None
        try:
            if cls._active_operation(client) is not None:
                return (
                    f"Manager {running} is still working. "
                    f"Open Manager {than} again when it has finished."
                )
            client.stop_manager(only_when_idle=True)
        except (ManagerUnavailable, ManagerApiError, requests.RequestException):
            # It may have ended meanwhile, or be stopping without having said so.
            pass
        if client._wait_for_shutdown_confirmation(timeout_seconds=30):
            return None
        return f"Manager {running} did not stop. Restart the computer to use {than}."

    @classmethod
    def _resume_pending_uninstall(
        cls,
        layout: WorkspaceLayout,
        *,
        timeout_seconds: float,
    ) -> None:
        pending = pending_uninstalls(layout)
        if not pending:
            return
        if len(pending) != 1:
            raise ManagerUnavailable("Multiple pending uninstalls require manual recovery.")
        operation_id = pending[0]
        deadline = time.monotonic() + timeout_seconds
        attempts = 0
        process: subprocess.Popen | None = None
        while time.monotonic() < deadline:
            # The lock is read before the status, and the process before both.
            # A helper writes its status before it lets go of the lock, so a
            # lock that is free here means any status it wrote is already there.
            return_code = process.poll() if process is not None else None
            busy = uninstall_helper_running(layout, operation_id)
            status = read_uninstall_status(layout, operation_id)
            state = str((status or {}).get("status") or "")
            if state.startswith("succeeded"):
                finalized = clear_uninstall_status(
                    layout,
                    operation_id,
                )
                raise ProductUninstalled(finalized or status or {})
            if state == "failed":
                # The helper restored the old manager; normal discovery below
                # will reconnect once it has completed startup.
                return
            if state == "recovery_required":
                raise ManagerUnavailable(
                    "Uninstall recovery requires manual intervention: "
                    + str((status or {}).get("rollback_error") or "unknown error")
                )
            if return_code is not None:
                if state == "cleanup_interrupted" and pending_uninstalls(layout) and attempts < 3:
                    process = None
                elif state:
                    raise ManagerUnavailable(f"Uninstall helper stopped with status {state}.")
                elif busy:
                    # Another helper is doing the uninstall and will write
                    # the status. Do not start a second one.
                    time.sleep(0.1)
                    continue
                else:
                    raise ManagerUnavailable(f"Uninstall helper exited with code {return_code}.")
            if process is None and not busy:
                process = cls.start_daemon(layout.workspace)
                attempts += 1
            time.sleep(0.1)
        raise ManagerUnavailable("Pending uninstall did not finish before the recovery timeout.")

    @staticmethod
    def start_daemon(workspace: str | Path, *, own_scope: bool = False) -> subprocess.Popen:
        layout = WorkspaceLayout.from_value(workspace)
        manager_pending = pending_handoffs(layout)
        uninstall_pending = pending_uninstalls(layout)
        if uninstall_pending and any(
            manager_handoff_is_waiting(layout, operation_id) for operation_id in manager_pending
        ):
            raise ManagerUnavailable("Multiple pending external handoffs require recovery.")
        if uninstall_pending:
            control = uninstall_control_root(layout)
            control.mkdir(parents=True, exist_ok=True)
            log_path = control / "uninstall-launch.log"
        else:
            layout.logs.mkdir(parents=True, exist_ok=True)
            log_path = layout.logs / "manager-launch.log"
        rotate_log(log_path)
        log = log_path.open("ab", buffering=0)
        pending = manager_pending
        stable = installed_launcher(layout)
        active = active_manager_bundle(layout)
        if (
            active is not None
            and stable is not None
            and _is_newer(stable.version, active.metadata.version)
        ):
            # A newer download was opened after an update made in the Manager.
            active = None
        cwd = str(active.application_root) if active is not None else str(layout.root)
        if uninstall_pending:
            cwd = str(uninstall_control_root(layout))
        fallback = LauncherRuntime(
            mode=("native_launcher" if bool(getattr(sys, "frozen", False)) else "python"),
            executable=current_runtime_executable(),
        )
        if uninstall_pending:
            command = uninstall_helper_command(
                layout,
                uninstall_pending[0],
            )
        elif (
            len(pending) == 1
            and not uninstall_pending
            and handoff_operation_waiting(layout, pending[0])
        ):
            command = runtime_command(
                staged_manager_helper(layout, pending[0]) or stable or fallback,
                action="handoff",
                workspace=layout.workspace,
                operation_id=pending[0],
            )
        elif active is not None:
            command = runtime_command(
                LauncherRuntime(
                    mode=active.metadata.runtime_kind,
                    executable=active.python,
                ),
                action="daemon",
                workspace=layout.workspace,
            )
        else:
            command = runtime_command(
                stable or fallback,
                action="daemon",
                workspace=layout.workspace,
            )
        environment, temporary_folder = host_process_environment(), None
        if not uninstall_pending and not pending:
            # Not for a helper: it moves or clears folders of the installation.
            environment, temporary_folder = packaged_process_environment(
                layout,
                environment,
            )

        def start(selected: list[str]) -> subprocess.Popen:
            return subprocess.Popen(
                selected,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                shell=False,
                cwd=cwd,
                env=environment,
                **detached_process_options(),
            )

        try:
            process = start_in_own_scope(layout, command, start) if own_scope else None
            if process is None:
                process = start(command)
        except Exception:
            log.close()
            discard_process_temporary(temporary_folder)
            raise
        log.close()
        claim_process_temporary(temporary_folder, process)
        # Keep a waiter alive for the detached child. On POSIX this prevents a
        # stopped manager becoming a zombie; on Windows it keeps Popen's
        # process handle owned until the daemon exits.
        threading.Thread(
            target=process.wait,
            name=f"pandrator-manager-reaper-{process.pid}",
            daemon=True,
        ).start()
        return process

    def request(
        self,
        method: str,
        path: str,
        *,
        json_payload: dict | None = None,
        idempotency_key: str | None = None,
        timeout: float | tuple[float, float] | None = 30,
        stream: bool = False,
    ) -> requests.Response:
        if (
            not path.startswith("/v1/")
            or "://" in path
            or method.upper() not in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"}
        ):
            raise ValueError("Manager client request is outside the v1 contract.")
        headers = {
            "Authorization": f"Bearer {self.secret}",
            "Accept": "application/json",
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        response = self.session.request(
            method,
            f"{self.descriptor.base_url.rstrip('/')}{path}",
            headers=headers,
            json=json_payload,
            timeout=timeout,
            stream=stream,
        )
        try:
            response_instance = str(response.headers.get("X-Pandrator-Manager-Instance") or "")
            if not hmac.compare_digest(
                response_instance,
                self.descriptor.instance_id,
            ):
                raise ManagerUnavailable("Manager response identity does not match its descriptor.")
            if response.status_code >= 400:
                try:
                    payload = response.json()
                except ValueError:
                    payload = {"error": {"message": response.text[:1000]}}
                raise ManagerApiError(response.status_code, payload)
        except BaseException:
            try:
                response.close()
            except Exception:
                pass
            raise
        return response

    def status(self) -> dict:
        return self.request("GET", "/v1/status").json()

    def recovery_page_ready(self) -> bool:
        """Whether the Manager still serves its own page and files.

        A timeout is a busy computer, not a missing page; any other answer
        other than 200 with HTML counts as a missing page.
        """

        try:
            response = self.session.get(
                f"{self.descriptor.base_url.rstrip('/')}/recovery",
                headers={"Accept": "text/html"},
                timeout=10,
            )
        except requests.Timeout:
            return True
        try:
            response_instance = str(response.headers.get("X-Pandrator-Manager-Instance") or "")
            if not hmac.compare_digest(
                response_instance,
                self.descriptor.instance_id,
            ):
                raise ManagerUnavailable("Manager response identity does not match its descriptor.")
            content_type = str(response.headers.get("Content-Type") or "")
            return (
                response.status_code == 200
                and "text/html" in content_type.casefold()
                and bool(response.content)
            )
        finally:
            try:
                response.close()
            except Exception:
                pass

    def components(self, *, summary: bool = False) -> list[dict]:
        """The components; in short for a menu, which an older Manager answers in full."""

        path = "/v1/components?summary=1" if summary else "/v1/components"
        return self.request("GET", path).json()["items"]

    def services(self) -> list[dict]:
        return self.request("GET", "/v1/services").json()["items"]

    def application(
        self,
        action: str | None = None,
        *,
        idempotency_key: str | None = None,
    ) -> dict:
        if action is None:
            return self.request("GET", "/v1/application").json()
        if action not in {"start", "stop", "restart"}:
            raise ValueError("Application action must be start, stop, or restart.")
        return self.request(
            "POST",
            f"/v1/application/{action}",
            json_payload={},
            idempotency_key=idempotency_key or str(uuid.uuid4()),
            timeout=10 * 60,
        ).json()

    def running_work(self) -> list[dict]:
        """What a stop of Pandrator would interrupt; nothing when it cannot be asked."""

        try:
            items = self.request("GET", "/v1/application/work").json()["items"]
        except (ManagerApiError, requests.RequestException, KeyError, ValueError):
            return []
        return [item for item in items if isinstance(item, dict) and item.get("label")]

    def launch(self, *, idempotency_key: str | None = None) -> str:
        """Start Pandrator if needed, wait until it answers, and say where it is."""

        return str(
            self.request(
                "POST",
                "/v1/application/launch",
                json_payload={},
                idempotency_key=idempotency_key or str(uuid.uuid4()),
                timeout=10 * 60,
            ).json()["launch_url"]
        )

    def releases(self) -> dict:
        return self.request("GET", "/v1/releases").json()

    def doctor(self) -> DoctorReport:
        return read_answer(DoctorReport, self.request("GET", "/v1/doctor", timeout=120).json())

    def legacy_report(self) -> dict:
        return self.request("GET", "/v1/legacy").json()

    def import_legacy(
        self,
        source_digest: str,
        *,
        idempotency_key: str | None = None,
    ) -> dict:
        return self.request(
            "POST",
            "/v1/legacy/import",
            json_payload={
                "source_digest": source_digest,
                "confirmed": True,
            },
            idempotency_key=idempotency_key or str(uuid.uuid4()),
        ).json()

    def create_plan(
        self,
        kind: OperationKind,
        desired: dict[str, DesiredComponentState],
        *,
        expected_revision: int | None = None,
        idempotency_key: str | None = None,
    ) -> OperationPlan:
        payload = {
            "kind": kind.value,
            "desired": {key: value.model_dump(mode="json") for key, value in desired.items()},
            "expected_revision": expected_revision,
        }
        response = self.request(
            "POST",
            "/v1/plans",
            json_payload=payload,
            idempotency_key=idempotency_key or str(uuid.uuid4()),
        )
        return read_answer(OperationPlan, response.json())

    def create_release_plan(
        self,
        manifest: dict,
        *,
        expected_revision: int | None = None,
        offline: bool = False,
        idempotency_key: str | None = None,
    ) -> OperationPlan:
        response = self.request(
            "POST",
            "/v1/releases/plans",
            json_payload={
                "manifest": manifest,
                "expected_revision": expected_revision,
                "offline": offline,
            },
            idempotency_key=idempotency_key or str(uuid.uuid4()),
        )
        return read_answer(OperationPlan, response.json())

    def create_uninstall_plan(
        self,
        *,
        expected_revision: int | None = None,
        purge_data: bool = False,
        export_data: str | None = None,
        idempotency_key: str | None = None,
    ) -> OperationPlan:
        response = self.request(
            "POST",
            "/v1/uninstall/plans",
            json_payload={
                "expected_revision": expected_revision,
                "purge_data": purge_data,
                "export_data": export_data,
            },
            idempotency_key=idempotency_key or str(uuid.uuid4()),
        )
        return read_answer(OperationPlan, response.json())

    def submit_operation(
        self,
        plan: OperationPlan,
        *,
        accepted_confirmations: tuple[str, ...] = (),
        idempotency_key: str | None = None,
    ) -> OperationRecord:
        response = self.request(
            "POST",
            "/v1/operations",
            json_payload={
                "plan_id": plan.id,
                "plan_digest": plan.digest,
                "accepted_confirmations": list(accepted_confirmations),
            },
            idempotency_key=idempotency_key or str(uuid.uuid4()),
        )
        return read_answer(OperationRecord, response.json())

    def runtime(
        self,
        action: str,
        service_ids: tuple[str, ...] = (),
        *,
        idempotency_key: str | None = None,
    ) -> list[dict]:
        if action not in {"start", "stop", "restart"}:
            raise ValueError("Runtime action must be start, stop, or restart.")
        return self.request(
            "POST",
            f"/v1/runtime/{action}",
            json_payload={"service_ids": list(service_ids)},
            idempotency_key=idempotency_key or str(uuid.uuid4()),
            timeout=10 * 60,
        ).json()["items"]

    def recovery_url(self, *, idempotency_key: str | None = None) -> str:
        return self.request(
            "POST",
            "/v1/recovery-sessions",
            json_payload={},
            idempotency_key=idempotency_key or str(uuid.uuid4()),
        ).json()["url"]

    def _wait_for_shutdown_confirmation(
        self,
        *,
        timeout_seconds: float = 10,
    ) -> bool:
        """Confirm that the exact manager process exited after a lost reply."""

        identity = ProcessIdentity(
            pid=self.descriptor.pid,
            create_time=self.descriptor.process_create_time,
            executable=self.descriptor.executable,
            manager_instance_id=self.descriptor.instance_id,
        )
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            try:
                if validate_identity(identity, mark=self._start_mark) is None:
                    return True
            except IdentityMismatch:
                # The recorded PID now refers to another process, so the exact
                # manager instance addressed by this client has exited.
                return True
            except IdentityInspectionFailed:
                # A transient inspection failure is not enough to claim that
                # an authenticated shutdown request succeeded.
                pass
            time.sleep(0.05)
        return False

    def stop_manager(
        self,
        *,
        only_when_idle: bool = False,
        idempotency_key: str | None = None,
    ) -> None:
        try:
            self.request(
                "POST",
                "/v1/runtime/stop-manager",
                json_payload={"only_when_idle": True} if only_when_idle else {},
                idempotency_key=idempotency_key or str(uuid.uuid4()),
            )
        except requests.ConnectionError:
            # The endpoint necessarily closes the server that is carrying its
            # own response. A slow event loop can therefore finish the
            # authenticated shutdown but drop the final response bytes.
            # Accept that disconnect only after the recorded PID/create-time/
            # executable identity is demonstrably gone.
            if self._wait_for_shutdown_confirmation():
                return
            raise
