"""Read-only installation diagnostics with typed repair targets."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .autostart import autostart_adapter, read_start_at_login_preference
from .components import ComponentRegistry
from .components.slots import active_component_path
from .context import ManagerContext
from .errors import ManagerError
from .launcher_runtime import (
    external_cleanup_runtime,
    installed_launcher,
    launcher_metadata_path,
    stable_launcher_path,
)
from .models import (
    ComponentState,
    DoctorCategory,
    DoctorCheck,
    DoctorReport,
    DoctorStatus,
    HealthState,
)
from .operations.tidy import working_folders
from .planning import Planner
from .preflight import long_for_windows
from .releases.bundles import validate_release_bundle
from .state import ManagerStore
from .state.migrations import MIGRATIONS
from .supervisor import READ_WAIT_SECONDS, ProcessSupervisor
from .tls import CA_ENVIRONMENT_KEYS, select_ca_bundle
from .tray_autostart import tray_autostart_status

_STALE_TRANSACTION_SECONDS = 24 * 60 * 60
_STALE_OPERATION_SECONDS = 60 * 60


def _check(
    check_id: str,
    category: DoctorCategory,
    status: DoctorStatus,
    message: str,
    *,
    repairable: bool = False,
    repair_target: str | None = None,
    **details: Any,
) -> DoctorCheck:
    return DoctorCheck(
        id=check_id,
        category=category,
        status=status,
        message=message,
        repairable=repairable,
        repair_target=repair_target,
        details=details,
    )


_REINSTALL_MANAGER = "Download the Manager again and open it."


def _read_json(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, "missing"
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as error:
        return None, f"{type(error).__name__}: {error}"
    if not isinstance(value, dict):
        return None, "JSON root is not an object"
    return value, None


# SQLite virtual machine steps between two looks at the stop event.
_STOP_CHECK_STEPS = 10_000


def _sqlite_health(
    path: Path,
    stop: threading.Event | None = None,
) -> tuple[str, dict[str, Any]]:
    """Inspect the Manager's own database through SQLite's read-only URI.

    ``quick_check`` reads the whole file, so only the Manager's small state
    database is checked here. The application library has its own route. When
    ``stop`` is set a full check is abandoned on shutdown.
    """

    if not path.is_file():
        return "missing", {"path": str(path)}
    uri = path.resolve(strict=False).as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection:
            if stop is not None:
                connection.set_progress_handler(stop.is_set, _STOP_CHECK_STEPS)
            quick_check = [
                str(row[0]) for row in connection.execute("PRAGMA quick_check").fetchall()
            ]
            user_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    except (OSError, sqlite3.Error) as error:
        if stop is not None and stop.is_set():
            return "stopped", {"path": str(path)}
        return "error", {
            "path": str(path),
            "error_type": type(error).__name__,
            "error": str(error),
        }
    return (
        ("ok" if quick_check == ["ok"] else "error"),
        {
            "path": str(path),
            "quick_check": quick_check,
            "user_version": user_version,
        },
    )


def _alembic_revision(path: Path) -> tuple[str, dict[str, Any]]:
    """Read Pandrator's Alembic revision without comparing it to Manager's schema."""

    if not path.is_file():
        return "missing", {"path": str(path)}
    uri = path.resolve(strict=False).as_uri() + "?mode=ro"
    deadline = time.monotonic() + 2
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as connection:
            connection.set_progress_handler(
                lambda: 1 if time.monotonic() >= deadline else 0,
                10_000,
            )
            row = connection.execute("SELECT version_num FROM alembic_version LIMIT 1").fetchone()
    except (OSError, sqlite3.Error) as error:
        if "no such table" in str(error).casefold():
            return "missing", {"path": str(path), "reason": "no_revision_table"}
        return "error", {
            "path": str(path),
            "error_type": type(error).__name__,
            "error": str(error)[:200],
        }
    revision = str(row[0] or "") if row is not None else ""
    if not revision:
        return "missing", {"path": str(path)}
    return "ok", {"path": str(path), "alembic_revision": revision}


_STEPS_PER_PAGE_ESTIMATE = 20
_PROGRESS_STEP_COUNT = 10_000


def _full_library_check(
    path: Path,
    *,
    progress: Callable[[int, int], None] | None = None,
    stop: threading.Event | None = None,
) -> dict[str, Any]:
    """Run SQLite's own integrity check, reporting pages and steps to callers."""

    if not path.is_file():
        return {
            "status": "missing",
            "path": str(path),
            "quick_check": ["database is missing"],
        }
    uri = path.resolve(strict=False).as_uri() + "?mode=ro"
    steps = 0
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as connection:
            total_pages = int(connection.execute("PRAGMA page_count").fetchone()[0])

            def handler() -> int:
                nonlocal steps
                if stop is not None and stop.is_set():
                    return 1
                steps += _PROGRESS_STEP_COUNT
                if progress is not None:
                    progress(steps, total_pages)
                return 0

            connection.set_progress_handler(handler, _PROGRESS_STEP_COUNT)
            quick_check = [
                str(row[0]) for row in connection.execute("PRAGMA quick_check").fetchall()
            ]
            user_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    except (OSError, sqlite3.Error) as error:
        if stop is not None and stop.is_set():
            return {"status": "stopped", "path": str(path)}
        # The primary code is the last byte of SQLite's extended one.
        code = getattr(error, "sqlite_errorcode", 0) & 0xFF
        if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            return {"status": "damaged", "path": str(path), "quick_check": [str(error)]}
        return {
            "status": "error",
            "path": str(path),
            "error_type": type(error).__name__,
            "message": str(error),
        }
    return {
        "status": "ok" if quick_check == ["ok"] else "damaged",
        "path": str(path),
        "quick_check": quick_check,
        "user_version": user_version,
        "pages_total": total_pages,
        "steps": steps,
    }


class ManagerDoctor:
    """Produce one bounded diagnostic snapshot without persisting observations."""

    def __init__(
        self,
        context: ManagerContext,
        store: ManagerStore,
        registry: ComponentRegistry,
        *,
        supervisor: ProcessSupervisor | None = None,
        stop: threading.Event | None = None,
        library_check: dict[str, Any] | None = None,
    ) -> None:
        self.context = context
        self.store = store
        self.registry = registry
        self.supervisor = supervisor
        self.stop = stop
        self.library_check = library_check
        self.planner = Planner(context, registry)

    def inspect(self) -> DoctorReport:
        checks: list[DoctorCheck] = []
        checks.extend(self._workspace_checks())
        # The database checks answer a stop themselves and report what they
        # found, so they run even then; no later group is started once the
        # Manager is shutting down.
        checks.extend(self._database_checks())
        if self.stop is None or not self.stop.is_set():
            checks.extend(self._release_checks())
            checks.extend(self._component_checks())
            checks.extend(self._service_checks())
            checks.extend(self._ownership_checks())
            checks.extend(self._integration_checks())
            checks.extend(self._transaction_checks())
        summary: dict[DoctorStatus, int] = {
            status: sum(check.status == status for check in checks)
            for status in ("pass", "warning", "error")
        }
        return DoctorReport(
            healthy=summary["error"] == 0,
            checks=tuple(checks),
            summary=summary,
            generated_at=datetime.now(timezone.utc),
        )

    def _workspace_checks(self) -> Iterable[DoctorCheck]:
        layout = self.context.layout
        try:
            usage = shutil.disk_usage(layout.root)
        except OSError as error:
            yield _check(
                "workspace.disk",
                "workspace",
                "error",
                "Workspace disk usage could not be inspected. "
                "Check that the drive of this folder is connected.",
                error_type=type(error).__name__,
            )
        else:
            reserve = 512 * 1024 * 1024
            yield _check(
                "workspace.disk",
                "workspace",
                "pass" if usage.free >= reserve else "warning",
                (
                    "Workspace disk headroom is available."
                    if usage.free >= reserve
                    else "Workspace disk headroom is below the safety reserve. "
                    "Free some space on this drive."
                ),
                free_bytes=usage.free,
                reserved_bytes=reserve,
            )
        writable = os.access(layout.root, os.W_OK) and os.access(
            layout.state,
            os.W_OK,
        )
        yield _check(
            "workspace.permissions",
            "workspace",
            "pass" if writable else "error",
            (
                "Workspace and manager state are writable by the current user."
                if writable
                else "Workspace or manager state is not writable by the current user. "
                "Give your user the right to write to this folder."
            ),
            path=str(layout.root),
        )
        long = os.name == "nt" and long_for_windows(
            str(layout.services / "kokoro" / "versions"), own_python=True
        )
        status = "warning" if long else "pass"
        yield _check(
            "workspace.path_length",
            "workspace",
            status,
            (
                "The path of this folder is long for the speech engines on Windows. "
                "Nothing needs doing while they work."
                if long
                else "The path of this folder is short enough."
            ),
            folder_length=len(str(layout.root)),
        )
        for key in CA_ENVIRONMENT_KEYS:
            value = str(self.context.environment.get(key) or "").strip()
            if not value:
                continue
            candidate = Path(value).expanduser().resolve(strict=False)
            yield _check(
                f"network.ca.{key.lower()}",
                "network",
                "pass" if candidate.is_file() else "error",
                (
                    f"{key} points to an existing CA bundle."
                    if candidate.is_file()
                    else f"{key} points to a missing CA bundle. "
                    "Correct or remove this setting and start the Manager again."
                ),
                path=str(candidate),
            )
        try:
            ca_bundle = select_ca_bundle(self.context.environment)
        except ManagerError as error:
            yield _check(
                "network.ca.selected",
                "network",
                "error",
                f"{error.message} Correct the certificate settings of this computer "
                "and start the Manager again.",
                **dict(error.details or {}),
            )
        else:
            yield _check(
                "network.ca.selected",
                "network",
                "pass",
                "A verified CA bundle is selected for secure downloads.",
                **ca_bundle.diagnostic_payload(),
            )

    def _database_checks(self) -> Iterable[DoctorCheck]:
        layout = self.context.layout
        state, details = _sqlite_health(layout.database, self.stop)
        schema_version: int | None = None
        if state == "ok":
            try:
                schema_version = self.store.schema_version()
            except (sqlite3.Error, ValueError) as error:
                state = "error"
                details["schema_error"] = str(error)
        expected = MIGRATIONS[-1][0] if MIGRATIONS else 0
        schema_ok = schema_version == expected
        if state == "stopped":
            manager_status = "warning"
            manager_message = (
                "The Manager stopped before the state database was checked. Run this again."
            )
        elif state == "ok" and schema_ok:
            manager_status = "pass"
            manager_message = "Manager state database is healthy and current."
        else:
            manager_status = "error"
            manager_message = (
                "Manager state database is missing, corrupt, or has an unexpected schema. "
                "Save a report for support before changing anything."
            )
        yield _check(
            "database.manager",
            "database",
            manager_status,
            manager_message,
            repairable=False,
            schema_version=schema_version,
            expected_schema_version=expected,
            **details,
        )
        app_database = layout.data / "pandrator.sqlite3"
        app_state, app_details = _alembic_revision(app_database)
        if app_state == "ok":
            status = "pass"
            message = (
                f"Pandrator application database is at revision {app_details['alembic_revision']}."
            )
        elif app_state == "missing":
            status = "warning"
            message = (
                "Pandrator application database revision is not present yet. "
                "It appears once Pandrator has been started."
            )
        else:
            status = "warning"
            message = (
                "Pandrator application database could not be read. "
                "If Pandrator does not open, save a report for support."
            )
        yield _check(
            "database.pandrator",
            "database",
            status,
            message,
            repairable=False,
            **app_details,
        )
        last = self.library_check
        if last is None or not last.get("finished_at"):
            yield _check(
                "database.pandrator.full_check",
                "database",
                "pass",
                "The full library check has not run yet.",
                repairable=False,
            )
        else:
            result = last.get("result") or {}
            outcome = result.get("status")
            if outcome == "ok":
                check_status = "pass"
                detail = "the library passed SQLite integrity checks."
            elif outcome == "stopped":
                check_status = "warning"
                detail = "it was stopped before it finished. Check the library again."
            elif outcome == "missing":
                check_status = "warning"
                detail = "no application database was found. Check again after using Pandrator."
            elif outcome == "error":
                check_status = "warning"
                detail = "the database could not be opened or read. Check the library again."
            else:
                check_status = "error"
                detail = (
                    "it reported a damaged database. Keep your backups and save a report "
                    "for support."
                )
            yield _check(
                "database.pandrator.full_check",
                "database",
                check_status,
                (f"The last full library check ran at {last['finished_at']}; " + detail),
                repairable=False,
                checked_at=last["finished_at"],
                status_of_check=outcome,
                quick_check=result.get("quick_check"),
            )

    def _release_checks(self) -> Iterable[DoctorCheck]:
        layout = self.context.layout
        pointer_path = layout.root / "app" / "current.json"
        pointer, _error = _read_json(pointer_path)
        if pointer is not None and pointer.get("component_id") == "pandrator":
            version = str(pointer.get("version") or "")
            slot = active_component_path(layout, "pandrator")
            if slot is not None and version and slot.name == version:
                yield _check(
                    "release.pandrator.pointer",
                    "release",
                    "pass",
                    ("Pandrator is active through a managed source-component slot."),
                    install_mode="source_component",
                    version=version,
                    slot_path=str(slot),
                )
            else:
                yield _check(
                    "release.pandrator.pointer",
                    "release",
                    "error",
                    "The active Pandrator component pointer is invalid.",
                    repairable=True,
                    repair_target="component:pandrator",
                    path=str(pointer_path),
                )
        product = "pandrator-manager"
        versions = layout.manager_versions
        pointer_path = layout.root / "manager" / "current.json"
        accepted = self.store.accepted_release(product)
        slots = self.store.release_slots(product)
        pointer, error = _read_json(pointer_path)
        if pointer is None:
            # Not installed yet is a state, not a problem.
            status = "error" if accepted or slots else "pass"
            yield _check(
                f"release.{product}.pointer",
                "release",
                status,
                (
                    f"The active {product} release pointer is invalid. {_REINSTALL_MANAGER}"
                    if status == "error"
                    else f"No managed {product} release is installed."
                ),
                reason=error,
                path=str(pointer_path),
            )
            return
        try:
            version = str(pointer["version"])
            slot = layout.require_within(
                str(pointer["path"]),
                roots=(versions,),
            )
            bundle = validate_release_bundle(
                slot,
                product=product,
                version=version,
            )
            digest = str(pointer.get("manifest_digest") or "")
            active_slots = [item for item in slots if item["active"]]
            accepted_matches = bool(
                accepted
                and accepted["version"] == version
                and accepted["manifest_digest"] == digest
            )
            slot_matches = bool(
                len(active_slots) == 1
                and Path(active_slots[0]["slot_path"]).resolve(strict=False) == bundle.root
                and active_slots[0]["version"] == version
                and active_slots[0]["manifest_digest"] == digest
                and active_slots[0]["healthy"]
            )
            if accepted is None and not slots:
                # A legacy/imported pointer can be structurally sound while
                # still lacking signed-release provenance.
                status = "warning"
                message = (
                    f"The {product} bundle is valid but has no accepted signed release record. "
                    "The next update of the Manager records one."
                )
            elif accepted_matches and slot_matches:
                status = "pass"
                message = f"The active {product} release is consistent."
            else:
                status = "error"
                message = (
                    f"The {product} pointer, slot, and accepted release records disagree. "
                    f"{_REINSTALL_MANAGER}"
                )
            yield _check(
                f"release.{product}.pointer",
                "release",
                status,
                message,
                version=version,
                slot_path=str(bundle.root),
                manifest_digest=digest,
                accepted_matches=accepted_matches,
                slot_matches=slot_matches,
            )
        except Exception as release_error:
            yield _check(
                f"release.{product}.pointer",
                "release",
                "error",
                f"The active {product} release pointer or bundle is invalid. {_REINSTALL_MANAGER}",
                path=str(pointer_path),
                reason=str(release_error),
            )

    def _component_checks(self) -> Iterable[DoctorCheck]:
        stored = self.store.component_records()
        for definition in self.registry.definitions():
            desired = stored.get(definition.id, (None, None))[0]
            try:
                inspection = self.planner.inspect(definition.id, desired)
            except Exception as error:
                repairs = "repair" in definition.supported_actions
                yield _check(
                    f"component.{definition.id}",
                    "component",
                    "error",
                    f"{definition.label} could not be inspected."
                    + ("" if repairs else " Save a report for support."),
                    repairable=repairs,
                    repair_target=f"component:{definition.id}" if repairs else None,
                    error_type=type(error).__name__,
                    reason=str(error),
                )
                continue
            wanted = desired is not None and desired.present
            if wanted and inspection.state != ComponentState.PRESENT:
                status = "error"
                repairable = inspection.state != ComponentState.UNSUPPORTED
            elif not wanted and inspection.state in {
                ComponentState.PRESENT,
                ComponentState.DEGRADED,
            }:
                status = "warning"
                repairable = True
            elif inspection.state in {
                ComponentState.DEGRADED,
                ComponentState.UNKNOWN,
            }:
                status = "warning"
                repairable = True
            else:
                status = "pass"
                repairable = False
            advice = ""
            if status != "pass" and not (repairable and "repair" in definition.supported_actions):
                repairable = False
                if inspection.state == ComponentState.UNSUPPORTED:
                    advice = " This computer does not support it; remove it if you do not need it."
                elif "install" in definition.supported_actions:
                    advice = " Remove it and install it again."
                else:
                    advice = " It can no longer be installed, so keep it if you still use it."
            yield _check(
                f"component.{definition.id}",
                "component",
                status,
                (
                    f"{definition.label} matches its recorded desired state."
                    if status == "pass"
                    else f"{definition.label} does not fully match its recorded desired state."
                    + advice
                ),
                repairable=repairable,
                repair_target=(f"component:{definition.id}" if repairable else None),
                desired_present=wanted,
                state=inspection.state.value,
                problems=list(inspection.problems),
                evidence=list(inspection.evidence),
            )

    def _service_checks(self) -> Iterable[DoctorCheck]:
        if self.supervisor is None:
            yield _check(
                "service.supervisor",
                "service",
                "warning",
                "Live supervisor diagnostics are unavailable in offline mode. "
                "Start the Manager to check the services.",
            )
            return
        services = self.supervisor.snapshot(wait_seconds=READ_WAIT_SECONDS)
        if not services:
            yield _check(
                "service.supervisor",
                "service",
                "pass",
                "No managed services are currently registered.",
            )
            return
        for service in services:
            health = service.health
            # Slow to answer is not broken: the supervisor waits for it, and a
            # repair would not help.
            slow = health is not None and health.state == HealthState.DEGRADED
            # An engine may install itself at its first start, for many minutes.
            starting = health is not None and health.state == HealthState.STARTING
            if starting:
                status = "pass"
            elif (
                not slow
                and service.desired_running
                and (health is None or health.state != HealthState.HEALTHY)
            ):
                status = "error"
            elif health is not None and health.state in {
                HealthState.DEGRADED,
                HealthState.UNHEALTHY,
                HealthState.FAILED,
            }:
                status = "warning"
            else:
                status = "pass"
            log_path = self.context.layout.logs / "services" / f"{service.id}.log"
            stopped = status != "pass" and not slow and service.process is None
            said = service.failure or (health.message if health is not None else "")
            advice = ""
            if stopped:
                if said:
                    advice = f" Its last message: {said.rstrip('.')}."
                advice += " Start it again."
            elif slow:
                advice = " Nothing needs doing; the Manager waits for it."
            elif status != "pass":
                advice = " Restart it under Activity, and look at its log if that does not help."
            yield _check(
                f"service.{service.id}",
                "service",
                status,
                (
                    f"Managed service {service.id} is starting."
                    if starting
                    else f"Managed service {service.id} is consistent with its desired state."
                    if status == "pass"
                    else f"Managed service {service.id} is slow to answer.{advice}"
                    if slow
                    else f"Managed service {service.id} is unhealthy or unexpectedly stopped."
                    + advice
                ),
                repairable=stopped,
                repair_target=f"service:{service.id}" if stopped else None,
                desired_running=service.desired_running,
                health=(health.model_dump(mode="json") if health is not None else None),
                process=(
                    service.process.model_dump(mode="json") if service.process is not None else None
                ),
                log_available=log_path.is_file(),
            )

    def _ownership_checks(self) -> Iterable[DoctorCheck]:
        layout = self.context.layout
        records = self.store.owned_paths()
        allowed_roots = (
            layout.root / "app",
            layout.root / "manager",
            layout.services,
            layout.environments,
            layout.bin,
            layout.logs,
            layout.cache,
            layout.state,
        )
        if not records:
            yield _check(
                "ownership.manifest",
                "ownership",
                "warning",
                "No manager ownership records have been committed. "
                "This is usual until something has been installed.",
            )
            return
        unsafe: list[str] = []
        missing: list[str] = []
        legacy: list[str] = []
        for record in records:
            selected = Path(str(record["path"])).resolve(strict=False)
            standard = any(
                selected == root.resolve(strict=False) or layout.contains(root, selected)
                for root in allowed_roots
            )
            evidence = record.get("evidence")
            markers = evidence.get("markers") if isinstance(evidence, dict) else None
            legacy_owned = bool(
                record.get("owner_kind") in {"legacy_component", "legacy_shared"}
                and selected != layout.root.resolve(strict=False)
                and layout.contains(layout.root, selected)
                and not (
                    selected == layout.data.resolve(strict=False)
                    or layout.contains(layout.data, selected)
                )
                and isinstance(markers, list)
                and markers
            )
            if not standard and not legacy_owned:
                unsafe.append(str(selected))
            elif not selected.exists():
                missing.append(str(selected))
            elif legacy_owned:
                legacy.append(str(selected))
        status = "error" if unsafe else ("warning" if missing or legacy else "pass")
        yield _check(
            "ownership.manifest",
            "ownership",
            status,
            (
                "Ownership records are contained and present."
                if status == "pass"
                else (
                    "Ownership records contain paths outside manager-owned roots. "
                    "Keep those folders and save a report for support."
                    if unsafe
                    else (
                        "Legacy positively identified paths remain outside the "
                        "versioned manager layout. Nothing needs doing."
                        if legacy
                        else "Some ownership records refer to missing paths. "
                        "Nothing needs doing unless a part of Pandrator fails."
                    )
                )
            ),
            record_count=len(records),
            unsafe_paths=unsafe,
            missing_paths=missing,
            legacy_paths=legacy,
        )

    def _integration_checks(self) -> Iterable[DoctorCheck]:
        layout = self.context.layout
        launcher_present = os.path.lexists(stable_launcher_path(layout)) or os.path.lexists(
            launcher_metadata_path(layout)
        )
        try:
            launcher = installed_launcher(
                layout,
                strict=launcher_present,
            )
            cleanup = external_cleanup_runtime(layout)
        except Exception as error:
            yield _check(
                "integration.launcher",
                "integration",
                "error",
                f"The installed stable launcher is corrupt or redirected. {_REINSTALL_MANAGER}",
                reason=str(error),
            )
        else:
            if launcher is not None:
                launcher_status = "pass"
                launcher_message = "The digest-verified stable launcher is available."
            elif cleanup is not None:
                launcher_status = "pass"
                launcher_message = (
                    "This PyPI/tool installation has an external cleanup Python runtime."
                    if cleanup.mode == "python"
                    else "This native Manager can copy its own runtime outside "
                    "the installation for cleanup."
                )
            else:
                launcher_status = "error"
                launcher_message = (
                    "No cleanup runtime can survive removal of the managed installation. "
                    f"{_REINSTALL_MANAGER}"
                )
            yield _check(
                "integration.launcher",
                "integration",
                launcher_status,
                launcher_message,
                mode=cleanup.mode if cleanup is not None else None,
                path=(str(cleanup.executable) if cleanup is not None else None),
            )
        try:
            status = autostart_adapter(layout).status()
        except Exception as error:
            yield _check(
                "integration.autostart",
                "integration",
                "warning",
                "Per-user manager autostart is unavailable on this platform. "
                "Open Pandrator from its icon or the launcher.",
                reason=str(error),
            )
            return
        # A systemd unit that is written but not enabled starts nothing.
        manager_starts = status.installed and status.enabled is not False
        preference = read_start_at_login_preference(layout)
        tray = tray_autostart_status(layout)
        tray_installed = bool(tray.get("installed"))
        start_enabled = preference if preference is not None else tray_installed
        if preference is True and not (tray_installed or manager_starts):
            check_status = "warning"
            message = (
                "Pandrator is set to start when you log in, but the login entry is missing. "
                "Switch 'Start Pandrator when I log in' off and on again under Maintenance."
            )
        elif start_enabled and tray_installed:
            check_status = "pass"
            message = "Pandrator starts when you log in."
        elif manager_starts:
            check_status = "pass"
            message = "Per-user manager autostart is installed."
        else:
            check_status = "pass"
            message = "Pandrator does not start when you log in."
        yield _check(
            "integration.autostart",
            "integration",
            check_status,
            message,
            supported=status.supported,
            installed=status.installed,
            enabled=status.enabled,
            active=status.active,
            path=status.path,
            platform_message=status.message,
            start_at_login=start_enabled,
            start_at_login_saved=preference,
            tray_installed=tray_installed,
            tray_path=tray.get("path"),
        )

    def _transaction_checks(self) -> Iterable[DoctorCheck]:
        layout = self.context.layout
        now = datetime.now(timezone.utc).timestamp()
        active = self.store.list_operations(active_only=True, limit=500)
        stale_operations = [
            operation.id
            for operation in active
            if now - operation.updated_at.timestamp() > _STALE_OPERATION_SECONDS
        ]
        active_ids = {operation.id for operation in active}
        orphaned: list[str] = []
        for root in (layout.staging, layout.backups):
            try:
                children = tuple(root.iterdir())
            except OSError:
                children = ()
            for child in children:
                try:
                    age = now - child.stat().st_mtime
                except OSError:
                    continue
                if child.name not in active_ids and age > _STALE_TRANSACTION_SECONDS:
                    orphaned.append(str(child))
        status = "warning" if stale_operations or orphaned else "pass"
        removed_by_tidy = {
            str(path) for path in working_folders(layout, self.store.list_operations(limit=500))
        }
        tidied = bool(orphaned) and set(orphaned) <= removed_by_tidy
        advice = (
            " The next install or update removes them."
            if tidied and not stale_operations
            else " Finish or cancel what is listed under Activity, and keep these folders "
            "until then; save a report for support if nothing is listed."
        )
        yield _check(
            "transaction.residue",
            "transaction",
            status,
            (
                "No stale operations or transactional residue were found."
                if status == "pass"
                else f"Stale operations or transactional residue need review.{advice}"
            ),
            repairable=tidied,
            repair_target="transaction-residue" if tidied else None,
            active_operation_ids=sorted(active_ids),
            stale_operation_ids=stale_operations,
            orphaned_paths=orphaned,
        )
