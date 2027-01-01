"""Pandrator browser-server, worker, and automation CLI."""

from __future__ import annotations

import argparse
import errno
import ipaddress
import json
import os
import shutil
import socket
import sys
import threading
import time
import traceback
import uuid
import webbrowser
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit, urlunsplit

import requests
from sqlalchemy import select

from pandrator.runtime import DataPaths, startup_status
from pandrator.runtime.service_logging import configure_service_logging
from pandrator.runtime.windows_paths import warn_if_data_root_too_long

from .accounts.auth import (
    ALL_SCOPES,
    AuthService,
    BootstrapTokenStore,
    issue_manager_browser_token,
)
from .accounts.automation_enrollment import AutomationEnrollmentService
from .api import create_app, static_directory
from .api_server import ApiShutdownIncomplete
from .api_server import serve_api as waitress_serve
from .artifacts.artifacts import ArtifactService
from .db.compaction import compact_if_asked
from .db.database import BACKGROUND_CHECKPOINT_SECONDS, WRITE_WAIT_MS, Database
from .db.models import (
    Artifact,
    Provider,
    ProviderModel,
    SessionRecord,
    SourceRecord,
    VoiceSample,
    utcnow,
)
from .jobs.job_inputs import artifact_job_ownership
from .jobs.job_registry import JobHandlerRegistry
from .jobs.jobs import JOB_WRITE_WAIT_MS, JobQueue, Worker, noop_handler
from .jobs.process_guard import another_live_worker, worker_liveness_dir
from .jobs.worker_shutdown import worker_termination
from .legacy_migration import LibraryUpgradeRefusal, import_legacy_data
from .library.backup import back_up_library
from .library.restore import is_open, prepare_restore, put_in_place, settle_restored_library
from .openapi import build_openapi_document
from .providers.tts_providers import TtsProviderRegistry
from .sessions.bundles import SessionBundleService
from .sessions.sessions import SessionService
from .settings.workflow_stage_types import stage_key_from_input
from .settings.workspace_settings import WorkspaceSettingsService
from .sounds.sound_project_service import ProjectSoundService
from .sounds.sound_registration import register_sound_jobs
from .sounds.sound_resolution_service import SoundResolutionService
from .sounds.sound_service import SoundService
from .startup_gate import StartupGate
from .subtitles.subtitle_review import SubtitleReviewService
from .workflow.job_handler_domains import DELIVERY_LANE_JOB_KINDS
from .workflow.workflow_handlers import WorkflowHandlers
from .workflow.workflow_prerequisites import WorkflowPrerequisiteService
from .workflow.workflows import WorkflowService


def _emit(value: Any, json_output: bool = False) -> None:
    if json_output:
        print(json.dumps(value, indent=2, ensure_ascii=False, default=str))
    elif isinstance(value, str):
        print(value)
    elif isinstance(value, list):
        for item in value:
            print(
                item if isinstance(item, str) else json.dumps(item, ensure_ascii=False, default=str)
            )
    else:
        print(json.dumps(value, indent=2, ensure_ascii=False, default=str))


def _paths(args) -> DataPaths:
    return DataPaths.from_value(getattr(args, "data_dir", None)).ensure()


def _warn_before_creating_data_root(args) -> None:
    # Resolve without creating anything: creating the data folders can itself
    # fail on a root too long for Windows paths.
    warn_if_data_root_too_long(DataPaths.from_value(getattr(args, "data_dir", None)).root)


def _database(
    args,
    *,
    checkpoint_interval: float | None = None,
    write_wait_ms: int = WRITE_WAIT_MS,
) -> tuple[DataPaths, Database]:
    """Open this data root's database for one command.

    ``checkpoint_interval`` copies committed WAL pages on a background thread
    instead of inside a commit, and ``write_wait_ms`` is how long a write waits
    for the lock; only the long-lived worker sets them.
    """
    paths = _paths(args)
    import_legacy_data(paths)
    return paths, Database(
        paths.database,
        checkpoint_interval=checkpoint_interval,
        write_wait_ms=write_wait_ms,
    )


@contextmanager
def _command_database(args: argparse.Namespace) -> Iterator[tuple[DataPaths, Database]]:
    paths, database = _database(args)
    try:
        yield paths, database
    finally:
        database.dispose()


class _Refused(RuntimeError):
    """The token may not do this."""


def _remote_mismatches(args, stage: str) -> list[dict[str, Any]] | None:
    """Which earlier steps have other settings now; None if the token may only start work."""
    try:
        return _remote_api(args, "GET", f"{stage}/settings-mismatches")["mismatches"]
    except _Refused:
        return None


def _remote_api(args, method: str, path: str, *, payload: Any = None, files: Any = None) -> Any:
    base = str(args.server or "").rstrip("/")
    token = str(args.token or os.environ.get("PANDRATOR_API_TOKEN") or "").strip()
    if not token:
        raise RuntimeError("API-client mode requires --token or PANDRATOR_API_TOKEN.")
    headers = {"Authorization": f"Bearer {token}", "X-Request-ID": str(uuid.uuid4())}
    try:
        response = requests.request(
            method,
            f"{base}/api/v1{path}",
            headers=headers,
            json=payload if files is None else None,
            files=files,
            timeout=300,
        )
    except requests.RequestException as error:
        raise RuntimeError(f"Could not reach Pandrator API: {error}") from error
    if not response.ok:
        body = (
            response.json()
            if response.headers.get("content-type", "").startswith("application/json")
            else {}
        )
        message = body.get("error", {}).get("message") if isinstance(body, dict) else None
        text = message or f"Pandrator API returned HTTP {response.status_code}."
        raise _Refused(text) if response.status_code == 403 else RuntimeError(text)
    if response.status_code == 204:
        return None
    return response.json()


def _remote_upload(args, source: str) -> str:
    path = Path(source).expanduser().resolve(strict=True)
    with path.open("rb") as handle:
        result = _remote_api(args, "POST", "/uploads", files={"file": (path.name, handle)})
    return str(result["artifact_id"])


def command_remote(args) -> int:
    """Dispatch supported operational commands through the versioned HTTP API."""

    command = args.command
    if command == "session":
        if args.session_command == "list":
            trashed = "?include_trashed=true" if args.include_trashed else ""
            result = _remote_api(args, "GET", f"/sessions{trashed}")
        elif args.session_command == "show":
            result = _remote_api(args, "GET", f"/sessions/{args.session_id}")
        elif args.session_command == "create":
            result = _remote_api(
                args,
                "POST",
                "/sessions",
                payload={
                    "name": args.name,
                    "workflow_kind": args.kind,
                    "source_language": args.source_language,
                    "target_language": args.target_language,
                    "workflow_preset": args.preset,
                    "included_stages": args.include or [],
                },
            )
        else:
            raise RuntimeError(
                "Remote session bundle transfer is not supported by this command; use managed artifact upload/download endpoints."
            )
    elif command == "job":
        if args.job_command == "list":
            result = _remote_api(args, "GET", f"/jobs?limit={args.limit}")
        elif args.job_command == "show":
            result = _remote_api(args, "GET", f"/jobs/{args.job_id}")
        elif args.job_command == "cancel":
            result = _remote_api(args, "POST", f"/jobs/{args.job_id}/cancel")
        else:
            result = _remote_api(
                args,
                "POST",
                "/jobs",
                payload={
                    "kind": args.kind,
                    "session_id": args.session_id,
                    "payload": json.loads(args.payload),
                    "max_attempts": args.max_attempts,
                },
            )
    elif command == "source":
        snapshot = _remote_api(args, "GET", f"/sessions/{args.session_id}/workflow")
        result = {"items": snapshot.get("sources", [])}
    elif command == "workflow":
        if args.workflow_command == "show":
            result = _remote_api(args, "GET", f"/sessions/{args.session_id}/workflow")
        else:
            stage = f"/sessions/{args.session_id}/stages/{args.stage}"
            settings = _stage_settings(args, lambda: _remote_mismatches(args, stage))
            result = _remote_api(args, "POST", f"{stage}/run", payload=settings)
    elif command == "artifact":
        session = f"&session_id={args.session_id}" if args.session_id else ""
        result = _remote_api(args, "GET", f"/artifacts?limit={args.limit}{session}")
    elif command == "document":
        result = _remote_api(args, "GET", f"/sessions/{args.session_id}/subtitles")
    elif command == "provider":
        result = _remote_api(args, "GET", "/providers")
    elif command == "voice":
        result = _remote_api(args, "GET", "/voices")
    elif command == "export":
        result = _remote_api(
            args,
            "POST",
            f"/sessions/{args.session_id}/stages/export/run",
            payload=json.loads(args.options),
        )
    elif command == "rvc":
        if args.rvc_command == "list":
            result = _remote_api(args, "GET", "/rvc/models")
        elif args.rvc_command == "upload":
            result = _remote_api(
                args,
                "POST",
                "/rvc/models",
                payload={
                    "pth_artifact_id": _remote_upload(args, args.weights),
                    "index_artifact_id": _remote_upload(args, args.index),
                },
            )
        else:
            settings = json.loads(args.settings)
            settings["rvc_model"] = args.model
            result = _remote_api(
                args,
                "POST",
                "/rvc/convert",
                payload={
                    "source_artifact_id": args.artifact_id,
                    "session_id": args.session_id,
                    "settings": settings,
                },
            )
    elif command == "auth":
        if args.auth_command != "automation-client":
            raise RuntimeError(
                "Remote auth mode supports only automation-client "
                "administration with an owner app.admin token."
            )
        if args.automation_client_command == "list":
            result = _remote_api(
                args,
                "GET",
                "/auth/automation-clients",
            )
        else:
            if not args.yes:
                raise RuntimeError("Automation-client revocation requires --yes.")
            _remote_api(
                args,
                "DELETE",
                (f"/auth/automation-clients/{args.client_id}"),
            )
            result = {"revoked": args.client_id}
    elif command == "openapi":
        result = _remote_api(args, "GET", "/openapi.json")
    else:
        raise RuntimeError(
            f"'{command}' is a standalone or server-management command and cannot use --server."
        )
    _emit(result, args.json)
    return 0


def _session_dict(record) -> dict:
    return {
        "id": record.id,
        "name": record.name,
        "workflow_kind": record.workflow_kind,
        "source_language": record.source_language,
        "target_language": record.target_language,
        "workflow_preset": record.workflow_preset,
        "status": record.status,
        "revision": record.revision,
    }


def _job_dict(job) -> dict:
    return {
        "id": job.id,
        "kind": job.kind,
        "session_id": job.session_id,
        "status": job.status,
        "progress": job.progress,
        "attempts": job.attempts,
        "error": job.error_message,
        "result": job.result_json,
    }


def command_migrate(args) -> int:
    paths = _paths(args)
    startup_status.activate(paths)
    try:
        result = import_legacy_data(paths)
    except Exception as error:
        startup_status.fail(str(error))
        raise
    startup_status.finish()
    _emit(result, args.json)
    return 0


@dataclass(frozen=True, slots=True)
class ServeNetworkProfile:
    public_url: str
    public_scheme: str
    remote: bool
    trusted_hosts: tuple[str, ...]
    browser_url: str


def _loopback_bind_host(value: str) -> bool:
    candidate = str(value or "").strip().split("%", 1)[0]
    if candidate.lower() == "localhost":
        return True
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    return bool(address.is_loopback or (mapped and mapped.is_loopback))


def _exact_trusted_host(value: str) -> str:
    candidate = str(value or "").strip().lower().rstrip(".")
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    if not candidate or any(character in candidate for character in "/?#@*"):
        raise ValueError("Trusted hosts must be exact hostnames or IP addresses.")
    try:
        address = ipaddress.ip_address(candidate.split("%", 1)[0])
    except ValueError:
        if len(candidate) > 253 or any(
            not label
            or len(label) > 63
            or label.startswith("-")
            or label.endswith("-")
            or not all(character.isalnum() or character == "-" for character in label)
            for label in candidate.split(".")
        ):
            raise ValueError("Trusted host is not a valid hostname.") from None
        return candidate
    return f"[{candidate}]" if address.version == 6 else candidate


def serve_network_profile(args) -> ServeNetworkProfile:
    """Validate browser-facing access before touching the application database."""

    public_url = str(args.public_url or "").strip().rstrip("/")
    public_scheme = ""
    public_hostname = ""
    public_port = None
    if public_url:
        parsed_public = urlsplit(public_url)
        try:
            invalid_public_url = (
                parsed_public.scheme not in {"http", "https"}
                or not parsed_public.hostname
                or parsed_public.username
                or parsed_public.password
                or parsed_public.path not in {"", "/"}
                or parsed_public.query
                or parsed_public.fragment
                or (parsed_public.port is not None and not 1 <= parsed_public.port <= 65535)
            )
        except ValueError:
            invalid_public_url = True
        if invalid_public_url:
            raise ValueError(
                "--public-url must be an HTTP(S) origin without credentials, "
                "a path, a query, or a fragment."
            )
        public_scheme = parsed_public.scheme.lower()
        public_hostname = str(parsed_public.hostname or "").lower().rstrip(".")
        public_port = parsed_public.port
        public_url = urlunsplit(
            (
                public_scheme,
                parsed_public.netloc.lower(),
                "",
                "",
                "",
            )
        )

    remote = not _loopback_bind_host(args.host) or bool(public_url)
    if remote and not public_url:
        raise ValueError("Remote mode requires the exact workstation-facing --public-url.")
    if remote and public_scheme == "https":
        if args.proxy_hops < 1:
            raise ValueError(
                "An HTTPS public URL requires --proxy-hops for the explicitly "
                "trusted reverse proxy."
            )
        if args.allow_insecure_remote:
            raise ValueError("--allow-insecure-remote cannot be combined with an HTTPS public URL.")
    elif remote:
        if not args.allow_insecure_remote:
            raise ValueError(
                "Refusing remote plain HTTP without --allow-insecure-remote. "
                "Prefer an HTTPS reverse proxy or pod ingress."
            )
        if args.proxy_hops:
            raise ValueError("Private-network HTTP cannot trust forwarded proxy headers.")
        if (public_port or 80) != args.port:
            raise ValueError(
                "A private-network public URL port must match --port because "
                "no reverse proxy is configured."
            )

    trusted = ["localhost", "127.0.0.1", "[::1]"]
    if public_hostname:
        trusted.append(public_hostname)
    trusted.extend(args.trusted_host or ())
    trusted_hosts = tuple(dict.fromkeys(_exact_trusted_host(value) for value in trusted))
    url_host = "127.0.0.1" if args.host in {"0.0.0.0", "::"} else args.host
    if ":" in url_host and not url_host.startswith("["):
        url_host = f"[{url_host}]"
    return ServeNetworkProfile(
        public_url=public_url,
        public_scheme=public_scheme,
        remote=remote,
        trusted_hosts=trusted_hosts,
        browser_url=public_url or f"http://{url_host}:{args.port}",
    )


REMOTE_OWNER_REQUIRED = (
    "Remote mode requires an initialized owner password. Run "
    "'pandrator auth init' first or provide PANDRATOR_OWNER_PASSWORD "
    "for first startup."
)


def _port_is_taken(error: OSError) -> bool:
    # Windows refuses a port that is held exclusively or reserved with 10013,
    # which Python reports as a plain "permission denied" in ``errno``.
    return error.errno == errno.EADDRINUSE or getattr(error, "winerror", None) == 10013


STOPPED_WHILE_PREPARING = (
    "Stopped while preparing; the upgrade runs again from the start next time."
)


def grant_pending_browser_tokens(
    app: Any, bootstrap: BootstrapTokenStore, tokens: list[str]
) -> None:
    """Register the browser tokens the holding app gave the Manager.

    Each is registered as the app's own handoff would have issued it, so in
    collaboration mode, or with the initial Administrator inactive, none is,
    and the browser asks to sign in, as it would have.
    """

    auth = app.extensions["pandrator"]["services"].auth
    for token in tokens:
        try:
            issue_manager_browser_token(auth, bootstrap, token=token)
        except PermissionError:
            continue


def command_serve(args) -> int:
    owner_password = str(os.environ.pop("PANDRATOR_OWNER_PASSWORD", "") or "")
    try:
        network = serve_network_profile(args)
    except ValueError as error:
        owner_password = ""
        print(str(error), file=sys.stderr)
        return 3

    _warn_before_creating_data_root(args)
    # The record must exist before the database work, which is the slow part,
    # and the store before the first request can ask for a token.
    paths = _paths(args)
    startup_status.activate(paths)
    bootstrap = BootstrapTokenStore()
    initial = str(os.environ.get("PANDRATOR_BOOTSTRAP_TOKEN") or "").strip()
    if initial:
        bootstrap.add(initial)
    gate = StartupGate(
        trusted_hosts=list(network.trusted_hosts),
        remote=network.remote,
        static_dir=static_directory(),
        database_name=paths.database.name,
        manager_handoff=not args.proxy_hops,
    )
    stop = threading.Event()
    exit_code = 0
    listening_at = time.monotonic()

    def refuse(message: str) -> None:
        """Record why the server cannot serve, and stop it listening."""

        nonlocal exit_code
        print(message, file=sys.stderr)
        startup_status.fail(message)
        exit_code = 3
        stop.set()

    def prepare() -> None:
        """Open and upgrade the database, then build and hand over the app."""

        nonlocal exit_code, owner_password
        try:
            # The paths were made already, before the port was bound.
            put_in_place(paths)
            _, database = _database(args)
            settle_restored_library(database, paths)
            compact_if_asked(paths)
            startup_status.report(startup_status.STARTING)
            initialized = False
            try:
                auth = AuthService(database)
                initialized = auth.initialized()
                if network.remote and not initialized and owner_password:
                    try:
                        auth.initialize_owner(owner_password)
                    except ValueError as error:
                        refuse(str(error))
                        return
                    initialized = True
            finally:
                database.dispose()
                owner_password = ""
            if network.remote and not initialized:
                refuse(REMOTE_OWNER_REQUIRED)
                return
            app = create_app(
                data_root=paths.root,
                trusted_hosts=list(network.trusted_hosts),
                proxy_hops=args.proxy_hops,
                secure_cookies=network.public_scheme == "https",
                bootstrap_tokens=bootstrap,
                public_origin=network.browser_url,
                remote_mode=network.remote,
            )
        except LibraryUpgradeRefusal as error:
            # The page shows the sentence itself, without a traceback.
            print(str(error), file=sys.stderr)
            startup_status.fail(str(error))
            exit_code = 3
            return
        except Exception as error:
            # The process stays up showing this: a restart would only run the
            # same preparation into the same failure.
            traceback.print_exc()
            startup_status.fail(f"{type(error).__name__}: {error}")
            exit_code = 3
            return
        # Tokens taken while preparing count their time from now.
        bootstrap.postpone(time.monotonic() - listening_at)
        # Ready first, then the app: the health that says ready is its own.
        startup_status.finish()
        gate.open(
            app,
            grant_pending=lambda tokens: grant_pending_browser_tokens(app, bootstrap, tokens),
        )

    def on_listening() -> None:
        nonlocal listening_at
        listening_at = time.monotonic()
        print(
            f"Pandrator API listening on http://{args.host}:{args.port}"
            + (f" (public URL: {network.browser_url})" if network.public_url else "")
            + " (getting ready)"
        )
        if args.open_browser:
            token = bootstrap.issue()
            webbrowser.open(f"{network.browser_url}/#bootstrap={token}")
        thread.start()

    thread = threading.Thread(target=prepare, name="pandrator-prepare", daemon=True)
    retire_resources = True
    try:
        waitress_serve(
            gate,
            host=args.host,
            port=args.port,
            threads=max(6, args.threads),
            url_scheme="http",
            # Only a configured reverse proxy may say who the client is.
            trust_loopback_proxy=bool(args.proxy_hops),
            loopback_too=network.remote,
            on_listening=on_listening,
            stop_event=stop,
        )
    except ApiShutdownIncomplete:
        retire_resources = False
        raise
    except OSError as error:
        # The preparation begins once the port is ours.
        if thread.ident is None and error.errno == errno.EADDRNOTAVAIL:
            print(
                f"This computer does not have the address {args.host} at the moment. Connect "
                "the network it belongs to, or choose another address for Pandrator.",
                file=sys.stderr,
            )
            return 1
        if thread.ident is not None or not _port_is_taken(error):
            raise
        print(
            f"Port {args.port} is in use. Pandrator may already be running: open "
            f"{network.browser_url}. To run another one beside it, choose a "
            "free port with --port.",
            file=sys.stderr,
        )
        return 1
    finally:
        prepared = gate.app
        # Retire application-owned resources only after request shutdown completes.
        if retire_resources and prepared is not None:
            # The gate hands over the Flask app that create_app built.
            cast(Any, prepared).extensions["pandrator"]["services"].close()
    if thread.is_alive() and prepared is None and exit_code == 0:
        # Only an interrupt of the work leaves it running; a refusal sets stop
        # too, and has said why already.
        print(STOPPED_WHILE_PREPARING, file=sys.stderr)
        exit_code = 3
    return exit_code


def _delivery_lane(
    database: Database,
    paths: DataPaths,
    queue: JobQueue,
    tts_providers: TtsProviderRegistry,
    worker_id: str,
) -> Worker | None:
    """Claim only delivery jobs beside the main worker loop, if any are registered.

    Its own handler instances keep its job's state apart from the job the main
    loop is running, as a second worker process would.
    """
    handlers = WorkflowHandlers(
        database, paths, tts_providers=tts_providers, jobs=queue
    ).handler_registry
    kinds = DELIVERY_LANE_JOB_KINDS.intersection(handlers)
    if not kinds:
        return None
    return Worker(
        queue,
        f"{worker_id}.delivery",
        {kind: handlers[kind] for kind in kinds},
        kinds=kinds,
        data_root=paths.root,
    )


def command_worker(args) -> int:
    configure_service_logging()
    _warn_before_creating_data_root(args)
    # A server preparing this folder is upgrading the same database, so going
    # on would run that upgrade again and queue on its write lock.
    startup_status.wait_while_server_prepares(_paths(args))
    # Its commits would otherwise run SQLite's inline WAL checkpoint while the
    # worker holds the single writer, stalling every lease renewal.
    paths, database = _database(
        args,
        checkpoint_interval=BACKGROUND_CHECKPOINT_SECONDS,
        write_wait_ms=JOB_WRITE_WAIT_MS,
    )
    tts_providers: TtsProviderRegistry | None = None
    exit_code = 0
    try:
        queue = JobQueue(database)
        artifacts = ArtifactService(database, paths)
        worker_id = args.worker_id or f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"

        conflict = another_live_worker(worker_liveness_dir(paths.database))
        if conflict:
            conflict_pid = int(conflict.get("pid") or 0)
            conflict_worker = str(conflict.get("worker_id") or "unknown")
            expected_companion = os.environ.get("PANDRATOR_EXPECTED_WORKERS") == "2"
            print(
                ("INFO: " if expected_companion else "WARNING: ")
                + "Another Pandrator worker appears to be active for this data root "
                f"(PID {conflict_pid}, worker {conflict_worker}). Concurrent queue "
                "processing is supported; ensure this additional worker is intentional.",
                file=sys.stderr,
            )
        handler_registry = JobHandlerRegistry()
        handler_registry.register("noop", noop_handler, domain="system")
        tts_providers = TtsProviderRegistry()
        workflow_handlers = WorkflowHandlers(
            database, paths, tts_providers=tts_providers, jobs=queue
        )
        for registration in workflow_handlers.handler_registry.registrations():
            handler_registry.register(
                registration.kind,
                registration.handler,
                domain=registration.domain,
                payload_contract=registration.payload_contract,
            )
        project_sounds = ProjectSoundService(database, artifacts)
        register_sound_jobs(
            handler_registry,
            SoundService(database, paths, artifacts, queue),
            workflow_handlers.sound_mixes,
            SoundResolutionService(
                database,
                paths,
                artifacts,
                queue,
                WorkspaceSettingsService(database),
                project_sounds,
            ),
        )
        worker = Worker(queue, worker_id, handler_registry, data_root=paths.root)
        lane = None
        if not args.once and os.environ.get("PANDRATOR_DELIVERY_LANE", "1") != "0":
            lane = _delivery_lane(database, paths, queue, tts_providers, worker_id)
        lanes = [worker] if lane is None else [worker, lane]

        def stop_all() -> None:
            for item in lanes:
                item.stop()

        with worker_termination(stop_all) as termination_requested:
            lane_thread = None
            try:
                if lane is not None:
                    lane_thread = threading.Thread(
                        target=lane.run_forever,
                        args=(args.poll_interval,),
                        kwargs={"stop_requested": termination_requested},
                        name="pandrator-delivery-lane",
                    )
                    lane_thread.start()
                if args.once:
                    # A one-shot worker proves its life as the loop does.
                    with worker.serving():
                        worker.run_once()
                        if worker.claims_blocked:
                            print(
                                "The jobs an earlier worker left under this worker id "
                                "could not be ended, so nothing was claimed.",
                                file=sys.stderr,
                            )
                            exit_code = 1
                else:
                    worker.run_forever(
                        args.poll_interval,
                        stop_requested=termination_requested,
                    )
            except KeyboardInterrupt:
                stop_all()
            finally:
                stop_all()
                if lane_thread is not None:
                    # The lane finishes its current job before stopping.
                    lane_thread.join()
    finally:
        try:
            if tts_providers is not None:
                tts_providers.close()
        finally:
            database.dispose()
    return exit_code


def _say_progress() -> Callable[[str, int, int], None]:
    said = -1

    def report(stage: str, done: int, total: int) -> None:
        nonlocal said
        percent = 100 * done // total if total else 0
        if percent != said:
            said = percent
            print(f"{stage}: {percent} % of {total / 1024**3:.1f} GB", file=sys.stderr)

    return report


def command_library_backup(args) -> int:
    with _command_database(args) as (paths, database):
        result = back_up_library(
            database,
            paths,
            args.folder,
            work_only=args.work_only,
            keys=args.keys,
            report=_say_progress(),
        )
    _emit(result, args.json)
    return 0


def command_library_restore(args) -> int:
    # The present library may be damaged, so it is not opened.
    paths = _paths(args)
    result = prepare_restore(paths, args.folder, report=_say_progress())
    in_place = not is_open(paths.database) and put_in_place(paths)
    if in_place:
        _, database = _database(args)
        try:
            settle_restored_library(database, paths)
        finally:
            database.dispose()
    else:
        print("Pandrator is running. Its next start puts the library in place.", file=sys.stderr)
    _emit({**result, "in_place": in_place}, args.json)
    return 0


def command_auth_init(args) -> int:
    with _command_database(args) as (_, database):
        password = args.password or os.environ.get("PANDRATOR_OWNER_PASSWORD")
        if not password:
            import getpass

            password = getpass.getpass("Owner password: ")
            confirmation = getpass.getpass("Confirm password: ")
            if password != confirmation:
                print("Passwords do not match.", file=sys.stderr)
                return 2
        AuthService(database).initialize_owner(password, replace=args.replace)
    _emit({"initialized": True}, args.json)
    return 0


def command_auth_token_create(args) -> int:
    with _command_database(args) as (_, database):
        record, raw = AuthService(database).create_api_token(
            args.label,
            scopes=args.scope,
            expires_at=(
                utcnow() + timedelta(days=args.expires_in_days)
                if args.expires_in_days is not None
                else None
            ),
            created_by="owner-cli",
        )
    _emit(
        {
            "id": record.id,
            "label": record.label,
            "token": raw,
            "scopes": list(record.scopes_json or []),
            "expires_at": record.expires_at,
        },
        args.json,
    )
    return 0


def command_auth_token_list(args) -> int:
    with _command_database(args) as (_, database):
        records = AuthService(database).list_tokens()
    _emit(
        [
            {
                "id": item.id,
                "label": item.label,
                "prefix": item.token_prefix,
                "created_at": item.created_at,
                "revoked_at": item.revoked_at,
            }
            for item in records
        ],
        args.json,
    )
    return 0


def command_auth_token_revoke(args) -> int:
    with _command_database(args) as (_, database):
        AuthService(database).revoke_token(args.token_id)
    _emit({"revoked": args.token_id}, args.json)
    return 0


def command_auth_automation_client_list(args) -> int:
    _, database = _database(args)
    auth = AuthService(database)
    try:
        items = AutomationEnrollmentService(
            database,
            auth,
        ).list_clients()
    finally:
        database.dispose()
    _emit({"items": items}, args.json)
    return 0


def command_auth_automation_client_revoke(args) -> int:
    if not args.yes:
        raise RuntimeError("Automation-client revocation requires --yes.")
    _, database = _database(args)
    auth = AuthService(database)
    try:
        AutomationEnrollmentService(
            database,
            auth,
        ).revoke(args.client_id)
    finally:
        database.dispose()
    _emit({"revoked": args.client_id}, args.json)
    return 0


def command_session_list(args) -> int:
    with _command_database(args) as (_, database):
        records = SessionService(database).list(include_trashed=args.include_trashed)
    _emit([_session_dict(record) for record in records], args.json)
    return 0


def command_session_create(args) -> int:
    with _command_database(args) as (paths, database):
        record = SessionService(database).create(
            args.name,
            workflow_kind=args.kind,
            source_language=args.source_language,
            target_language=args.target_language,
            workflow_preset=args.preset,
            included_stages=args.include or [],
        )
        (paths.sessions / record.storage_key).mkdir(parents=True, exist_ok=False)
    _emit(_session_dict(record), args.json)
    return 0


def command_session_show(args) -> int:
    with _command_database(args) as (_, database):
        record = SessionService(database).get(args.session_id)
    _emit(_session_dict(record), args.json)
    return 0


def command_session_export(args) -> int:
    paths, database = _database(args)
    try:
        destination = Path(args.output).expanduser().resolve()
        result = SessionBundleService(database, paths).export_bundle(
            args.session_id, destination, include_sources=not args.exclude_sources
        )
        result = {
            **result,
            "contents": "files only",
            "note": (
                "This export carries files, their lineage, and the project's language, "
                "preset and stages. A file can hold the text of the project. Voice and "
                "other settings, prepared speech plans and editing work are not restored "
                "by an import."
            ),
        }
        _emit(result, args.json)
        return 0
    finally:
        database.dispose()


def command_session_import(args) -> int:
    paths, database = _database(args)
    try:
        result = SessionBundleService(database, paths).import_bundle(
            Path(args.bundle), name=args.name
        )
        _emit(result, args.json)
        return 0
    finally:
        database.dispose()


def command_job_list(args) -> int:
    with _command_database(args) as (_, database):
        records = JobQueue(database).list(args.limit)
    _emit([_job_dict(record) for record in records], args.json)
    return 0


def command_job_enqueue(args) -> int:
    with _command_database(args) as (_, database):
        try:
            payload = json.loads(args.payload)
        except json.JSONDecodeError as error:
            print(f"Invalid --payload JSON: {error}", file=sys.stderr)
            return 2
        record = JobQueue(database).enqueue(
            args.kind, payload, session_id=args.session_id, max_attempts=args.max_attempts
        )
    _emit(_job_dict(record), args.json)
    return 0


def command_job_show(args) -> int:
    with _command_database(args) as (_, database):
        record = JobQueue(database).get(args.job_id)
    _emit(_job_dict(record), args.json)
    return 0


def command_job_cancel(args) -> int:
    with _command_database(args) as (_, database):
        record = JobQueue(database).request_cancel(args.job_id)
    _emit(_job_dict(record), args.json)
    return 0


def command_source_list(args) -> int:
    _, database = _database(args)
    try:
        with database.session() as session:
            records = list(
                session.scalars(
                    select(SourceRecord)
                    .where(SourceRecord.session_id == args.session_id)
                    .order_by(SourceRecord.created_at)
                ).all()
            )
            _emit(
                [
                    {
                        "id": item.id,
                        "kind": item.kind,
                        "name": item.display_name,
                        "artifact_id": item.artifact_id,
                        "content_hash": item.content_hash,
                    }
                    for item in records
                ],
                args.json,
            )
        return 0
    finally:
        database.dispose()


def command_workflow_show(args) -> int:
    _, database = _database(args)
    try:
        _emit(WorkflowService(database, JobQueue(database)).snapshot(args.session_id), args.json)
        return 0
    finally:
        database.dispose()


def _stage_settings(
    args: argparse.Namespace, mismatches: Callable[[], list[dict[str, Any]] | None]
) -> dict[str, Any]:
    """The settings of a run. What was made with other settings is kept, unless asked otherwise."""
    settings = json.loads(args.settings)
    if not isinstance(settings, dict):
        raise ValueError("--settings must be a JSON object.")
    if args.stage != "generate_audio" or args.rerun_changed_prerequisites:
        return settings
    changed_stages = mismatches()
    if changed_stages is None:
        from .settings.workflow_stages import AUDIOBOOK_STAGES, DUBBING_STAGES

        # A step that has no result yet runs all the same.
        settings["reuse_stages"] = sorted(
            {stage.key for stage in (*AUDIOBOOK_STAGES, *DUBBING_STAGES)} - {args.stage, "export"}
        )
        print(
            "This token may not read the project, so what is there of the earlier steps is "
            "used without looking for changed settings; "
            "pass --rerun-changed-prerequisites to recreate what they changed.",
            file=sys.stderr,
        )
        return settings
    if changed_stages:
        settings["reuse_stages"] = [item["stage"] for item in changed_stages]
    for item in changed_stages:
        changed = ", ".join(item["changed_fields"]) or "settings"
        print(
            f"Reusing the existing {item['stage']} output even though {changed} changed; "
            "pass --rerun-changed-prerequisites to recreate it.",
            file=sys.stderr,
        )
    return settings


def command_workflow_run(args) -> int:
    paths, database = _database(args)
    try:
        settings = _stage_settings(
            args,
            lambda: WorkflowPrerequisiteService(database, paths).settings_mismatches(
                args.session_id, args.stage
            ),
        )
        job = WorkflowService(database, JobQueue(database)).run_stage(
            args.session_id, args.stage, settings
        )
        _emit(_job_dict(job), args.json)
        return 0
    finally:
        database.dispose()


def command_artifact_list(args) -> int:
    _, database = _database(args)
    try:
        with database.session() as session:
            statement = select(Artifact).order_by(Artifact.created_at.desc()).limit(args.limit)
            if args.session_id:
                statement = statement.where(Artifact.session_id == args.session_id)
            records = list(session.scalars(statement).all())
            _emit(
                [
                    {
                        "id": item.id,
                        "session_id": item.session_id,
                        "role": item.role,
                        "kind": item.kind,
                        "path": item.relative_path,
                        "state": item.state,
                        "sha256": item.content_hash,
                    }
                    for item in records
                ],
                args.json,
            )
        return 0
    finally:
        database.dispose()


def command_document_show(args) -> int:
    paths, database = _database(args)
    try:

        def session_dir(session_id):
            with database.session() as session:
                record = session.get(SessionRecord, session_id)
                if record is None:
                    raise KeyError(session_id)
                return paths.sessions / record.storage_key

        review = SubtitleReviewService(database, ArtifactService(database, paths), session_dir)
        _emit(review.documents(args.session_id), args.json)
        return 0
    finally:
        database.dispose()


def command_provider_list(args) -> int:
    _, database = _database(args)
    try:
        with database.session() as session:
            from .ownership.provider_identity import provider_namespace

            namespace = provider_namespace(session)
            providers = list(
                session.scalars(
                    select(Provider)
                    .where(Provider.workspace_id == namespace.workspace_id)
                    .order_by(Provider.label)
                ).all()
            )
            payload = []
            for provider in providers:
                models = list(
                    session.scalars(
                        select(ProviderModel)
                        .where(ProviderModel.provider_id == provider.id)
                        .order_by(ProviderModel.model_id)
                    ).all()
                )
                payload.append(
                    {
                        "id": provider.id,
                        "key": provider.provider_key,
                        "label": provider.label,
                        "base_url": provider.base_url,
                        "models": [
                            {
                                "id": item.model_id,
                                "active": item.is_active,
                                "default": item.is_default,
                                "temperature": item.default_temperature,
                                "reasoning": item.default_reasoning_effort,
                            }
                            for item in models
                        ],
                    }
                )
            _emit(payload, args.json)
        return 0
    finally:
        database.dispose()


def command_voice_list(args) -> int:
    _, database = _database(args)
    try:
        with database.session() as session:
            from .ownership.voice_queries import voices_in_workspace

            voices = voices_in_workspace(session)
            payload = []
            for voice in voices:
                samples = list(
                    session.scalars(
                        select(VoiceSample).where(VoiceSample.voice_id == voice.id)
                    ).all()
                )
                payload.append(
                    {
                        "id": voice.id,
                        "name": voice.name,
                        "language": voice.language,
                        "samples": len(samples),
                        "reviewed_transcripts": sum(item.transcript_reviewed for item in samples),
                    }
                )
            _emit(payload, args.json)
        return 0
    finally:
        database.dispose()


def command_rvc_list(args) -> int:
    from pandrator.logic import rvc_handler

    _paths(args)
    available = rvc_handler.is_rvc_available()
    _emit(
        {"available": available, "items": rvc_handler.get_rvc_models() if available else []},
        args.json,
    )
    return 0


def _import_cli_artifact(paths: DataPaths, database: Database, source: str, role: str) -> Artifact:
    source_path = Path(source).expanduser().resolve(strict=True)
    destination = paths.uploads / f"{uuid.uuid4()}-{source_path.name}"
    shutil.copy2(source_path, destination)
    return ArtifactService(database, paths).register(
        destination, kind="source", role=role, metadata={"original_filename": source_path.name}
    )


def command_rvc_upload(args) -> int:
    paths, database = _database(args)
    try:
        weights = _import_cli_artifact(paths, database, args.weights, "rvc_upload")
        index = _import_cli_artifact(paths, database, args.index, "rvc_upload")
        with database.immediate_session() as session:
            owner = artifact_job_ownership(session, [weights.id, index.id], project_scoped=False)
            job = JobQueue(database).enqueue_in_session(
                session,
                "rvc.model.upload",
                {"pth_artifact_id": weights.id, "index_artifact_id": index.id},
                workspace_id=owner.workspace_id,
                resource_keys=["service:rvc"],
            )
        _emit(_job_dict(job), args.json)
        return 0
    finally:
        database.dispose()


def command_rvc_convert(args) -> int:
    _, database = _database(args)
    try:
        settings = json.loads(args.settings)
        settings["rvc_model"] = args.model
        with database.immediate_session() as session:
            owner = artifact_job_ownership(session, [args.artifact_id], session_id=args.session_id)
            job = JobQueue(database).enqueue_in_session(
                session,
                "rvc.convert",
                {
                    "source_artifact_id": args.artifact_id,
                    "session_id": args.session_id,
                    "settings": settings,
                },
                session_id=args.session_id,
                workspace_id=owner.workspace_id,
                project_id=owner.project_id,
            )
        _emit(_job_dict(job), args.json)
        return 0
    finally:
        database.dispose()


def command_export_create(args) -> int:
    _, database = _database(args)
    try:
        job = WorkflowService(database, JobQueue(database)).run_stage(
            args.session_id, "export", json.loads(args.options)
        )
        _emit(_job_dict(job), args.json)
        return 0
    finally:
        database.dispose()


def command_doctor(args) -> int:
    with _command_database(args) as (paths, database):
        reports = ArtifactService(database, paths).reconcile()
    result = {"ok": not reports, "data_root": str(paths.root), "artifact_issues": reports}
    _emit(result, args.json)
    return 0 if not reports else 4


def command_openapi(args) -> int:
    payload = build_openapi_document()
    if args.output:
        Path(args.output).write_text(json.dumps(payload, indent=2), encoding="utf-8")
        _emit({"written": str(Path(args.output).resolve())}, args.json)
    else:
        _emit(payload, True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pandrator", description="Pandrator browser server and automation CLI"
    )
    parser.add_argument("--data-dir", help="Pandrator data root (or PANDRATOR_DATA_DIR).")
    parser.add_argument(
        "--server", help="Use a running Pandrator API instead of standalone data-root access."
    )
    parser.add_argument("--token", help="API token for --server (or PANDRATOR_API_TOKEN).")
    parser.add_argument("--json", action="store_true", help="Emit stable machine-readable JSON.")
    commands = parser.add_subparsers(dest="command", required=True)

    migrate = commands.add_parser(
        "migrate", help="Import legacy Qt metadata into the web database."
    )
    migrate.set_defaults(handler=command_migrate)

    serve = commands.add_parser(
        "serve", help="Run the Flask API and Svelte application with Waitress."
    )
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8097)
    serve.add_argument("--threads", type=int, default=12)
    serve.add_argument("--trusted-host", action="append", default=[])
    serve.add_argument(
        "--proxy-hops",
        type=int,
        choices=range(4),
        default=0,
        help="Trust this many explicitly configured reverse proxies.",
    )
    serve.add_argument(
        "--public-url",
        help="Exact browser-facing HTTP(S) origin when using LAN access or a reverse proxy.",
    )
    serve.add_argument("--allow-insecure-remote", action="store_true")
    serve.add_argument("--open-browser", action=argparse.BooleanOptionalAction, default=True)
    serve.set_defaults(handler=command_serve)

    worker = commands.add_parser("worker", help="Run the durable job worker.")
    worker.add_argument("--worker-id")
    worker.add_argument("--once", action="store_true")
    worker.add_argument("--poll-interval", type=float, default=0.5)
    worker.set_defaults(handler=command_worker)

    library = commands.add_parser("library", help="Back up the whole library, or restore it.")
    library_commands = library.add_subparsers(dest="library_command", required=True)
    library_backup = library_commands.add_parser(
        "backup", help="Copy the library into a folder. A second copy takes only what is new."
    )
    library_backup.add_argument("folder", help="A new or empty folder, or one with a backup.")
    library_backup.add_argument(
        "--work-only",
        action="store_true",
        help="Leave out what can be made again: exports, joined narration, soundtracks, previews.",
    )
    library_backup.add_argument(
        "--keys", action="store_true", help="Take the file with the keys of the services along."
    )
    library_backup.set_defaults(handler=command_library_backup)
    library_restore = library_commands.add_parser(
        "restore",
        help="Put a backup in place of the library, which is kept beside it.",
    )
    library_restore.add_argument("folder", help="The folder with the backup.")
    library_restore.set_defaults(handler=command_library_restore)

    auth = commands.add_parser(
        "auth",
        help=("Initialize the owner and manage API tokens or automation clients."),
    )
    auth_commands = auth.add_subparsers(dest="auth_command", required=True)
    auth_init = auth_commands.add_parser("init")
    auth_init.add_argument("--password")
    auth_init.add_argument("--replace", action="store_true")
    auth_init.set_defaults(handler=command_auth_init)
    token = auth_commands.add_parser("token")
    token_commands = token.add_subparsers(dest="token_command", required=True)
    token_create = token_commands.add_parser("create")
    token_create.add_argument("--label", default="CLI token")
    token_create.add_argument(
        "--scope",
        action="append",
        required=True,
        choices=sorted(ALL_SCOPES),
        help="Grant one explicit API scope; repeat for additional scopes.",
    )
    token_create.add_argument(
        "--expires-in-days",
        type=int,
        choices=range(1, 366),
        metavar="DAYS",
    )
    token_create.set_defaults(handler=command_auth_token_create)
    token_list = token_commands.add_parser("list")
    token_list.set_defaults(handler=command_auth_token_list)
    token_revoke = token_commands.add_parser("revoke")
    token_revoke.add_argument("token_id")
    token_revoke.set_defaults(handler=command_auth_token_revoke)
    automation_client = auth_commands.add_parser(
        "automation-client",
        help="List or revoke enrolled native automation clients.",
    )
    automation_client_commands = automation_client.add_subparsers(
        dest="automation_client_command",
        required=True,
    )
    automation_client_list = automation_client_commands.add_parser("list")
    automation_client_list.set_defaults(handler=command_auth_automation_client_list)
    automation_client_revoke = automation_client_commands.add_parser("revoke")
    automation_client_revoke.add_argument("client_id", type=uuid.UUID)
    automation_client_revoke.add_argument(
        "--yes",
        action="store_true",
        help="Confirm revocation of the client and all of its tokens.",
    )
    automation_client_revoke.set_defaults(handler=command_auth_automation_client_revoke)

    session = commands.add_parser("session", help="Manage sessions.")
    session_commands = session.add_subparsers(dest="session_command", required=True)
    session_list = session_commands.add_parser("list")
    session_list.add_argument("--include-trashed", action="store_true")
    session_list.set_defaults(handler=command_session_list)
    session_create = session_commands.add_parser("create")
    session_create.add_argument("name")
    session_create.add_argument(
        "--kind",
        choices=["audiobook", "subtitles", "voiceover", "media_edit"],
        default="audiobook",
    )
    session_create.add_argument("--source-language", default="auto")
    session_create.add_argument("--target-language")
    session_create.add_argument("--preset", default="custom")
    session_create.add_argument("--include", action="append")
    session_create.set_defaults(handler=command_session_create)
    session_show = session_commands.add_parser("show")
    session_show.add_argument("session_id")
    session_show.set_defaults(handler=command_session_show)
    session_export = session_commands.add_parser(
        "export",
        help=(
            "Export a session's files to a bundle, without what an import cannot "
            "restore: settings, prepared speech plans and editing work."
        ),
        description=(
            "Export a session's files, their lineage, and its language, preset and "
            "stages to a bundle. A file can hold the text of the project. An import "
            "does not restore settings, prepared speech plans or editing work."
        ),
    )
    session_export.add_argument("session_id")
    session_export.add_argument("output")
    session_export.add_argument(
        "--exclude-sources", action="store_true", help="Leave out uploaded source files too."
    )
    session_export.set_defaults(handler=command_session_export)
    session_import = session_commands.add_parser(
        "import",
        help="Import a session bundle made by 'session export'.",
        description=(
            "Import the files, language, preset and stages of a session bundle made "
            "by 'session export'. Settings, prepared speech plans and editing work "
            "are not restored."
        ),
    )
    session_import.add_argument("bundle")
    session_import.add_argument("--name")
    session_import.set_defaults(handler=command_session_import)

    job = commands.add_parser("job", help="Inspect and control durable jobs.")
    job_commands = job.add_subparsers(dest="job_command", required=True)
    job_list = job_commands.add_parser("list")
    job_list.add_argument("--limit", type=int, default=100)
    job_list.set_defaults(handler=command_job_list)
    job_enqueue = job_commands.add_parser("enqueue")
    job_enqueue.add_argument("kind")
    job_enqueue.add_argument("--payload", default="{}")
    job_enqueue.add_argument("--session-id")
    job_enqueue.add_argument("--max-attempts", type=int, default=1)
    job_enqueue.set_defaults(handler=command_job_enqueue)
    job_show = job_commands.add_parser("show")
    job_show.add_argument("job_id")
    job_show.set_defaults(handler=command_job_show)
    job_cancel = job_commands.add_parser("cancel")
    job_cancel.add_argument("job_id")
    job_cancel.set_defaults(handler=command_job_cancel)

    source = commands.add_parser("source", help="Inspect imported session sources.")
    source_commands = source.add_subparsers(dest="source_command", required=True)
    source_list = source_commands.add_parser("list")
    source_list.add_argument("session_id")
    source_list.set_defaults(handler=command_source_list)

    workflow = commands.add_parser("workflow", help="Inspect and run workflow stages.")
    workflow_commands = workflow.add_subparsers(dest="workflow_command", required=True)
    workflow_show = workflow_commands.add_parser("show")
    workflow_show.add_argument("session_id")
    workflow_show.set_defaults(handler=command_workflow_show)
    workflow_run = workflow_commands.add_parser("run")
    workflow_run.add_argument("session_id")
    workflow_run.add_argument("stage", type=stage_key_from_input)
    workflow_run.add_argument("--settings", default="{}")
    workflow_run.add_argument(
        "--rerun-changed-prerequisites",
        action="store_true",
        help="Recreate prerequisite outputs (correction, translation) whose settings changed instead of reusing them.",
    )
    workflow_run.set_defaults(handler=command_workflow_run)

    artifact = commands.add_parser("artifact", help="Inspect managed artifacts.")
    artifact_commands = artifact.add_subparsers(dest="artifact_command", required=True)
    artifact_list = artifact_commands.add_parser("list")
    artifact_list.add_argument("--session-id")
    artifact_list.add_argument("--limit", type=int, default=100)
    artifact_list.set_defaults(handler=command_artifact_list)

    document = commands.add_parser(
        "document", help="Inspect subtitle revisions and comparison lineage."
    )
    document_commands = document.add_subparsers(dest="document_command", required=True)
    document_show = document_commands.add_parser("show")
    document_show.add_argument("session_id")
    document_show.set_defaults(handler=command_document_show)

    provider = commands.add_parser(
        "provider", help="Inspect configured providers and model defaults."
    )
    provider_commands = provider.add_subparsers(dest="provider_command", required=True)
    provider_list = provider_commands.add_parser("list")
    provider_list.set_defaults(handler=command_provider_list)

    voice = commands.add_parser("voice", help="Inspect voice references and transcript readiness.")
    voice_commands = voice.add_subparsers(dest="voice_command", required=True)
    voice_list = voice_commands.add_parser("list")
    voice_list.set_defaults(handler=command_voice_list)

    rvc = commands.add_parser("rvc", help="Manage RVC models and conversion jobs.")
    rvc_commands = rvc.add_subparsers(dest="rvc_command", required=True)
    rvc_list = rvc_commands.add_parser("list")
    rvc_list.set_defaults(handler=command_rvc_list)
    rvc_upload = rvc_commands.add_parser("upload")
    rvc_upload.add_argument("weights")
    rvc_upload.add_argument("index")
    rvc_upload.set_defaults(handler=command_rvc_upload)
    rvc_convert = rvc_commands.add_parser("convert")
    rvc_convert.add_argument("artifact_id")
    rvc_convert.add_argument("--model", required=True)
    rvc_convert.add_argument("--session-id")
    rvc_convert.add_argument("--settings", default="{}")
    rvc_convert.set_defaults(handler=command_rvc_convert)

    export = commands.add_parser("export", help="Queue a session export.")
    export_commands = export.add_subparsers(dest="export_command", required=True)
    export_create = export_commands.add_parser("create")
    export_create.add_argument("session_id")
    export_create.add_argument("--options", default="{}")
    export_create.set_defaults(handler=command_export_create)

    doctor = commands.add_parser("doctor", help="Validate managed artifacts and state.")
    doctor.set_defaults(handler=command_doctor)
    openapi = commands.add_parser("openapi", help="Print or write the OpenAPI contract.")
    openapi.add_argument("--output")
    openapi.set_defaults(handler=command_openapi)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.server:
            return int(command_remote(args) or 0)
        from pandrator.logic.model_acquisition import host_model_acquisition_scope

        from .accounts.execution_actor import HostActor, execution_actor_scope

        with execution_actor_scope(HostActor("pandrator-cli")), host_model_acquisition_scope():
            return int(args.handler(args) or 0)
    except KeyError as error:
        print(f"Not found: {error.args[0]}", file=sys.stderr)
        return 5
    except (ValueError, RuntimeError) as error:
        print(str(error), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
