"""Thin API-client CLI with stopped-manager bootstrap and recovery commands."""

from __future__ import annotations

import argparse
import copy
import json
import os
import shlex
import subprocess
import sys
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import requests
from pydantic import ValidationError

from .application_work import concerns_pandrator, in_words
from .assistant_bridge import environment_problem, stdio_entry, stdio_unavailable
from .audio_cpp_inventory import CATALOGUE_ONLY_PACKAGES
from .autostart import autostart_adapter
from .cli_plan import describe_plan
from .client import (
    ManagerApiError,
    ManagerClient,
    ManagerUnavailable,
    ProductUninstalled,
    read_answer,
)
from .components import builtin_registry
from .components.audiocpp import MODEL_PACKAGES, SUPPORTED_MODEL_IDS
from .components.builtin import AudioCppComponentDriver
from .components.slots import active_component_path
from .context import (
    WorkspaceLayout,
    folder_holds_installation,
    workspace_for_folder_choice,
)
from .daemon import run_daemon
from .desktop import host_process_environment, open_desktop_url
from .errors import ManagerError
from .models import (
    TERMINAL_OPERATION_STATES,
    ComputeVariant,
    DesiredComponentState,
    OperationKind,
    OperationRecord,
    OperationState,
)
from .planning import _approximate_size
from .runtime_specs import application_root, runtime_python
from .uninstall import (
    clear_uninstall_status,
    read_uninstall_status,
)
from .workspace_selection import default_workspace

# Kept equal to pandrator_mcp.host_config.HOST_PROGRAMS; the Manager does not
# import pandrator_mcp.
MCP_CONFIG_HOSTS = (
    "codex",
    "claude-code",
    "opencode",
    "antigravity",
    "claude-desktop",
    "cursor",
    "vscode",
)

# How long a command that waits goes on without hearing from the Manager.
_NO_CONTACT_SECONDS = 5 * 60

# Only these commands may create an installation in an empty folder.  All
# others stop and say that nothing is installed there.
_INSTALLATION_CREATING_COMMANDS = frozenset({"setup", "daemon", "start-manager", "install"})


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pandrator-manager",
        description="Install, supervise, update, repair, and recover Pandrator.",
    )
    parser.add_argument(
        "--workspace",
        default=str(default_workspace()),
        help="Parent directory containing the Pandrator workspace.",
    )
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("status", help="Show manager state.")
    doctor = subparsers.add_parser(
        "doctor",
        help="Run non-mutating installation diagnostics.",
    )
    doctor.add_argument(
        "--errors-only",
        action="store_true",
        help="Show only warnings and errors.",
    )
    subparsers.add_parser(
        "legacy",
        help="Inspect a legacy installer workspace without changing it.",
    )
    legacy_import = subparsers.add_parser(
        "legacy-import",
        help="Review or import positively identified legacy state.",
    )
    legacy_import.add_argument("--source-digest")
    legacy_import.add_argument("--idempotency-key")
    legacy_import.add_argument(
        "--yes",
        action="store_true",
        help="Confirm import of the exact inspected legacy configuration.",
    )
    subparsers.add_parser(
        "releases",
        help="Show accepted Manager release slots.",
    )
    subparsers.add_parser("list", help="List component definitions and state.")

    models = subparsers.add_parser("models", help="List the speech models that can be installed.")
    models.add_argument(
        "--language", metavar="XX", help="Only models that speak this language code."
    )
    models.add_argument("--installed", action="store_true", help="Only installed ones.")
    models.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    daemon = subparsers.add_parser("daemon", help="Run the manager in the foreground.")
    daemon.add_argument("--port", type=int)
    daemon.add_argument("--no-silero", action="store_true")
    subparsers.add_parser("start-manager", help="Start or connect to the manager.")
    subparsers.add_parser("stop-manager", help="Stop only the manager daemon.")

    mcp_config = subparsers.add_parser(
        "mcp-config",
        help="Print a local MCP configuration for an agent host.",
    )
    mcp_config.add_argument(
        "host",
        choices=MCP_CONFIG_HOSTS,
    )
    mcp_config.add_argument(
        "--server-name",
        default="pandrator",
        help="Override the host-visible MCP server name.",
    )
    mcp_config.add_argument(
        "--include-credential",
        action="store_true",
        help=(
            "Print the address of the running service with its secret instead; store it "
            "in a private user configuration. Without this the entry holds no key."
        ),
    )

    subparsers.add_parser(
        "mcp-stdio",
        help="Run the managed MCP server on standard input and output.",
    )

    mcp_paths = subparsers.add_parser(
        "mcp-paths",
        help="Manage the local directories exposed to the managed MCP.",
    )
    mcp_path_commands = mcp_paths.add_subparsers(
        dest="mcp_path_command",
        required=True,
    )
    mcp_path_commands.add_parser("list", help="List approved local paths.")
    source_add = mcp_path_commands.add_parser(
        "source-add",
        help="Expose one local input directory under an opaque name.",
    )
    source_add.add_argument("name")
    source_add.add_argument("path", type=Path)
    source_add.add_argument("--replace", action="store_true")
    source_remove = mcp_path_commands.add_parser(
        "source-remove",
        help="Stop exposing one named local input directory.",
    )
    source_remove.add_argument("name")
    output_set = mcp_path_commands.add_parser(
        "output-set",
        help="Choose the local directory for downloaded artifacts.",
    )
    output_set.add_argument("path", type=Path)
    mcp_path_commands.add_parser(
        "output-clear",
        help="Disable local artifact materialization.",
    )

    for command in ("release-plan", "release-update"):
        release = subparsers.add_parser(
            command,
            help=(
                "Review a signed Manager release plan."
                if command == "release-plan"
                else "Review or execute a signed Manager release."
            ),
        )
        release.add_argument(
            "--manifest",
            type=Path,
            required=True,
            help="Path to the signed JSON Manager release manifest.",
        )
        release.add_argument("--expected-revision", type=int)
        release.add_argument("--offline", action="store_true")
        release.add_argument("--idempotency-key")
        release.add_argument("--yes", action="store_true")
        release.add_argument("--wait", action="store_true")
        release.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    uninstall = subparsers.add_parser(
        "uninstall",
        help="Review or execute complete product uninstall.",
    )
    uninstall_mode = uninstall.add_mutually_exclusive_group()
    uninstall_mode.add_argument(
        "--preserve-data",
        action="store_true",
        help="Preserve user data (the default).",
    )
    uninstall_mode.add_argument(
        "--purge-data",
        action="store_true",
        help="Permanently remove user data after any requested export.",
    )
    uninstall.add_argument(
        "--export-data",
        type=Path,
        help="Create a verified ZIP archive at this new path before removal.",
    )
    uninstall.add_argument("--expected-revision", type=int)
    uninstall.add_argument("--idempotency-key")
    uninstall.add_argument(
        "--yes",
        action="store_true",
        help="Accept the exact destructive confirmations and execute.",
    )
    uninstall.add_argument("--wait", action="store_true")
    uninstall.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    open_command = subparsers.add_parser(
        "open",
        help="Open Pandrator or the setup/recovery interface.",
    )
    open_command.add_argument("--recovery", action="store_true")

    plan_help = {
        "plan": "Prepare an exact operation plan.",
        "install": "Prepare an installation plan.",
        "update": "Prepare an update plan.",
        "repair": "Prepare a repair plan.",
        "remove": "Prepare a removal plan.",
    }
    for command, kind in (
        ("plan", None),
        ("install", OperationKind.INSTALL),
        ("update", OperationKind.UPDATE),
        ("repair", OperationKind.REPAIR),
        ("remove", OperationKind.REMOVE),
    ):
        plan = subparsers.add_parser(command, help=plan_help[command])
        if kind is None:
            plan.add_argument(
                "--kind",
                choices=[value.value for value in OperationKind],
                default=OperationKind.INSTALL.value,
            )
        plan.add_argument(
            "--component",
            action="append",
            default=[],
            metavar="ID[:COMPUTE[:QUANTIZATION]]",
            help=(
                "Component to plan. COMPUTE and QUANTIZATION default to the "
                "component's stored settings, or auto when none are stored; "
                "its other settings are kept."
            ),
        )
        plan.add_argument("--absent", action="append", default=[], metavar="ID")
        if command in {"plan", "install", "update"}:
            plan.add_argument(
                "--model",
                action="append",
                default=[],
                metavar="ID",
                help="Speech model to have; repeat for the exact list wanted.",
            )
            plan.add_argument(
                "--add-model",
                action="append",
                default=[],
                metavar="ID",
                help="Speech model to add to the installed ones; repeatable.",
            )
        plan.add_argument("--expected-revision", type=int)
        plan.add_argument("--idempotency-key")
        plan.add_argument(
            "--yes",
            action="store_true",
            help="Accept all listed confirmations and execute the exact plan.",
        )
        plan.add_argument("--wait", action="store_true")
        plan.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        if command == "update":
            plan.add_argument(
                "--no-restart",
                action="store_true",
                help="Leave a running Pandrator on the old version until you restart it.",
            )
        plan.set_defaults(operation_kind=kind)

    for action in ("start", "stop", "restart"):
        runtime = subparsers.add_parser(
            f"runtime-{action}",
            help=f"{action.title()} selected managed services.",
        )
        runtime.add_argument(
            "services",
            nargs="*",
            help=(
                "Service IDs, or component names such as pandrator or audio_cpp. "
                "Nothing means all of them."
            ),
        )
        runtime.add_argument("--idempotency-key")
        runtime.set_defaults(runtime_action=action)

    operations = subparsers.add_parser("operations", help="List durable operations.")
    operations.add_argument("--active", action="store_true")
    operation = subparsers.add_parser("operation", help="Show one durable operation.")
    operation.add_argument("operation_id")
    cancel = subparsers.add_parser("cancel", help="Request operation cancellation.")
    cancel.add_argument("operation_id")
    cancel.add_argument("--idempotency-key")

    automation_client = subparsers.add_parser(
        "automation-client",
        help=("List or revoke Manager recovery automation clients as the local workspace owner."),
    )
    automation_client_commands = automation_client.add_subparsers(
        dest="automation_client_command",
        required=True,
    )
    automation_client_commands.add_parser("list")
    automation_client_revoke = automation_client_commands.add_parser("revoke")
    automation_client_revoke.add_argument("client_id", type=uuid.UUID)
    automation_client_revoke.add_argument("--idempotency-key")
    automation_client_revoke.add_argument(
        "--yes",
        action="store_true",
        help="Confirm revocation of the client and all of its tokens.",
    )

    autostart = subparsers.add_parser(
        "autostart",
        help="Configure per-user manager startup.",
    )
    autostart.add_argument("action", choices=("status", "enable", "disable"))
    autostart.add_argument(
        "--no-activate",
        action="store_true",
        help="Write integration files without enabling them now.",
    )
    return parser


def _desired(
    args: argparse.Namespace,
    *,
    listed_components_present: bool = True,
    stored: Mapping[str, Mapping[str, Any]] | None = None,
    kind: OperationKind | None = None,
) -> dict[str, DesiredComponentState]:
    """Build the requested state, filling unstated parts from stored settings.

    ``stored`` maps a component ID to the desired state the Manager keeps for
    it. It is used only for listed components: a ``--component`` value keeps
    the stored compute, quantization and options unless the spec gives them.
    ``--absent`` and ``remove`` start from nothing, as before.
    """
    desired: dict[str, DesiredComponentState] = {}
    models = list(getattr(args, "model", None) or ())
    added = list(getattr(args, "add_model", None) or ())
    listed = list(args.component)
    # Naming a model selects the speech server by itself.
    if (models or added) and not any(
        value.split(":", 2)[0].strip() == "audio_cpp" for value in listed
    ):
        listed.append("audio_cpp")
    for value in listed:
        parts = value.split(":", 2)
        component_id = parts[0].strip()
        if not component_id:
            raise ValueError("Component ID cannot be empty.")
        current = (stored or {}).get(component_id) or {}
        given_compute = parts[1].lower() if len(parts) > 1 and parts[1] else None
        if given_compute is not None:
            compute = ComputeVariant(given_compute)
        else:
            compute = ComputeVariant(str(current.get("compute") or ComputeVariant.AUTO.value))
        quantization = parts[2].strip() or None if len(parts) > 2 else current.get("quantization")
        options = copy.deepcopy(current.get("options") or {})
        if component_id == "audio_cpp" and (models or added):
            options.pop("models", None)
            options.pop("add_models", None)
            options["models" if models else "add_models"] = models or added
        if (
            component_id == "pandrator"
            and listed_components_present
            and kind in {OperationKind.INSTALL, OperationKind.UPDATE, OperationKind.REPAIR}
        ):
            # An update leaves Pandrator as it was, running or stopped. What was
            # installed or repaired is started, as the page does.
            options["start_after_install"] = kind != OperationKind.UPDATE
            if getattr(args, "no_restart", False):
                options["restart_if_running"] = False
        desired[component_id] = DesiredComponentState(
            present=listed_components_present,
            compute=compute,
            quantization=quantization,
            options=options,
        )
    for component_id in args.absent:
        selected = str(component_id).strip()
        if not selected:
            raise ValueError("Absent component ID cannot be empty.")
        desired[selected] = DesiredComponentState(
            present=False,
            compute=ComputeVariant.AUTO,
        )
    if not desired:
        raise ValueError("At least one --component or --absent value is required.")
    return desired


def _check_model_arguments(args: argparse.Namespace, kind: OperationKind) -> None:
    models = getattr(args, "model", None)
    added = getattr(args, "add_model", None)
    if not (models or added):
        return
    if models and added:
        raise ValueError(
            "Use --model or --add-model, not both: --model gives the exact list "
            "of models, --add-model adds to the installed ones."
        )
    if kind == OperationKind.REMOVE:
        raise ValueError("Models are not chosen when removing a component.")
    for model_id in (*(models or ()), *(added or ())):
        if reason := CATALOGUE_ONLY_PACKAGES.get(model_id):
            raise ValueError(f"{model_id} is not offered: {reason}.")
    if "audio_cpp" in (value.strip() for value in args.absent):
        raise ValueError("Models cannot be chosen while audio_cpp is being removed.")


_LICENCE_CLASSES = {
    "permitted": "commercial use allowed",
    "permitted_with_attribution": "commercial use allowed with credit",
    "conditional": "commercial use with conditions",
    "noncommercial": "non-commercial use only",
}


def _list_models(args: argparse.Namespace) -> int:
    """Print the models from the data this Manager ships; no daemon needed."""

    definition = builtin_registry().definition("audio_cpp")
    models = [
        model
        for model in definition.models
        # "gen" makes sounds and music.
        if model.id in SUPPORTED_MODEL_IDS and MODEL_PACKAGES[model.id].task != "gen"
    ]
    if args.installed:
        layout = WorkspaceLayout.from_value(args.workspace)
        active = active_component_path(layout, "audio_cpp")
        installed = AudioCppComponentDriver.installed_model_ids(active) if active else ()
        models = [model for model in models if model.id in (installed or ())]
    wanted = str(args.language or "").strip().casefold().split("-")[0]
    rows = []
    for model in sorted(models, key=lambda item: item.id):
        languages = [str(code) for code in model.model_info.get("supported_languages") or ()]
        if wanted and wanted not in {code.casefold().split("-")[0] for code in languages}:
            continue
        licence = (model.model_info.get("license") or {}).get("commercial_use")
        rows.append(
            {
                "id": model.id,
                "name": model.label.removesuffix(" GGUF"),
                "download_bytes": model.estimated_download_bytes,
                "languages": languages,
                "licence": _LICENCE_CLASSES.get(str(licence), "licence not checked"),
            }
        )
    if args.json:
        _render(rows, as_json=True)
        return 0
    for row in rows:
        print(
            "  ".join(
                (
                    row["id"],
                    row["name"],
                    _approximate_size(row["download_bytes"] or 0),
                    ",".join(row["languages"]) or "languages not stated",
                    row["licence"],
                )
            )
        )
    if not rows:
        print("No models match.", file=sys.stderr)
    return 0


_READ_ONLY_COMMANDS = frozenset(
    {
        "status",
        "doctor",
        "list",
        "legacy",
        "releases",
        "operations",
        "operation",
        "mcp-config",
    }
)


def _command_changes_something(args: argparse.Namespace) -> bool:
    """Whether a command was asked to change something, not only to report."""

    if args.command in _READ_ONLY_COMMANDS:
        return False
    if args.command == "mcp-paths":
        return getattr(args, "mcp_path_command", "") != "list"
    if args.command == "automation-client":
        return getattr(args, "automation_client_command", "") != "list"
    if args.command == "autostart":
        return args.action != "status"
    if args.command == "legacy-import":
        return bool(args.yes)
    if args.command in {"uninstall", "release-update", "plan", "release-plan"}:
        return bool(args.yes)
    return True


def _unconfirmed_change(args: argparse.Namespace) -> bool:
    """A command that would change something, run without ``--yes``."""

    return (
        args.command in {"install", "update", "repair", "remove", "uninstall", "release-update"}
        and not args.yes
    )


def _render(payload: Any, *, as_json: bool) -> None:
    if hasattr(payload, "model_dump"):
        payload = payload.model_dump(mode="json")
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2))
        return
    if isinstance(payload, list) and payload and "definition" in payload[0]:
        for item in payload:
            definition = item.get("definition", {})
            inspection = item.get("inspection", {})
            print(
                f"{definition.get('id', '?'):20} "
                f"{inspection.get('state', 'unknown'):12} "
                f"{definition.get('label', '')}"
            )
        return
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2))


def _may_interrupt(client: ManagerClient, args: argparse.Namespace) -> bool:
    """Ask a person at the terminal before work is broken off; a script is not asked."""
    if (
        args.runtime_action == "start"
        or not (sys.stdin.isatty() and sys.stderr.isatty())
        or not concerns_pandrator(args.services)
    ):
        return True
    work = client.running_work()
    lost = [in_words(item) for item in work if not item.get("pauses")]
    if work and not lost:
        print("Pandrator ends after the present passage.", file=sys.stderr)
    if not lost:
        return True
    print(
        f"Pandrator is busy: {', '.join(lost)}. This would have to be started again.",
        file=sys.stderr,
    )
    print("Go on? [y/N] ", end="", file=sys.stderr, flush=True)
    return sys.stdin.readline().strip().casefold() in {"y", "yes"}


def _command_line(workspace: str | Path, *words: str) -> str:
    """The command a person types for this installation."""

    command = ["pandrator-manager"]
    if str(workspace) != str(default_workspace()):
        command += ["--workspace", str(workspace)]
    return shlex.join((*command, *words))


def _no_answer(args: argparse.Namespace, error: Exception) -> int:
    """Say that an answer is late or lost, and how to see what came of it."""

    late = isinstance(error, (requests.Timeout, TimeoutError))
    message = (
        "The Manager did not answer in time." if late else "The connection to the Manager was lost."
    )
    if args.command in {"install", "update", "repair", "remove", "uninstall", "release-update"}:
        words = ("operations", "--active")
    elif args.command.startswith("runtime-") or args.command == "doctor":
        words = ("doctor",)
    else:
        words = ("status",)
    if _command_changes_something(args):
        message += " What you asked for may still be going on."
    message += f" See with: {_command_line(args.workspace, *words)}"
    if args.json:
        print(
            json.dumps(
                {"error": {"code": "manager_no_answer", "message": message}}, ensure_ascii=False
            ),
            file=sys.stderr,
        )
    else:
        print(f"Error: {message}", file=sys.stderr)
    return 2


def _wait_for_operation(
    client: ManagerClient,
    operation: OperationRecord,
) -> OperationRecord | dict[str, Any]:
    uninstall_resume: subprocess.Popen | None = None
    said: str | None = None
    answered = time.monotonic()
    while operation.state not in TERMINAL_OPERATION_STATES:
        status = None
        # What it is doing, beside the result on stdout.
        if operation.detail and operation.detail != said:
            said = operation.detail
            print(said, file=sys.stderr, flush=True)
        if operation.kind == OperationKind.UNINSTALL:
            status = read_uninstall_status(
                client.layout,
                operation.id,
            )
            if status is not None:
                state = str(status.get("status") or "")
                if state.startswith("succeeded"):
                    finalized = clear_uninstall_status(
                        client.layout,
                        operation.id,
                    )
                    return finalized or status
                if state in {"failed", "recovery_required"}:
                    return status
                if state == "cleanup_interrupted":
                    if uninstall_resume is None or uninstall_resume.poll() is not None:
                        uninstall_resume = ManagerClient.start_daemon(client.layout.workspace)
                    time.sleep(0.2)
                    continue
        time.sleep(0.5)
        try:
            operation = read_answer(
                OperationRecord,
                client.request(
                    "GET",
                    f"/v1/operations/{operation.id}",
                ).json(),
            )
            answered = time.monotonic()
        except (ManagerApiError, ManagerUnavailable, requests.RequestException):
            # An uninstallation takes the Manager away and reports in a file.
            if status is None and time.monotonic() - answered > _NO_CONTACT_SECONDS:
                raise ManagerUnavailable(
                    f"The Manager has not answered for {_NO_CONTACT_SECONDS // 60} minutes. "
                    f"Operation {operation.id} may still be going on. See it with: "
                    + _command_line(client.layout.workspace, "operation", operation.id)
                ) from None
            if operation.kind == OperationKind.UNINSTALL:
                continue
            try:
                client = ManagerClient.discover(client.layout.workspace)
            except ManagerUnavailable:
                continue
    if operation.explanation:
        print(operation.explanation, file=sys.stderr)
    return operation


def _run_application_mcp(
    client: ManagerClient,
    arguments: tuple[str, ...],
) -> str:
    """Run a bounded MCP administration command in the application runtime."""

    layout = client.layout
    python = runtime_python(layout)
    root = application_root(layout)
    if not python.is_file():
        raise ValueError(
            environment_problem(layout)
            or "The Pandrator application runtime is unavailable; repair the "
            "installation before administering MCP."
        )
    command = (str(python), "-m", "pandrator_mcp", *arguments)
    try:
        completed = subprocess.run(
            command,
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env={**host_process_environment(), "PYTHONUTF8": "1"},
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError(
            "The Pandrator application runtime could not run the MCP administration command."
        ) from error
    if completed.returncode != 0 or not completed.stdout.strip():
        problem = environment_problem(layout)
        if problem:
            raise ValueError(problem)
        lines = [line.strip() for line in str(completed.stderr).splitlines() if line.strip()]
        raise ValueError(
            "The installed application runtime could not complete the MCP "
            "administration command; repair or update the installation."
            + (f" The last message was: {lines[-1][:300]}" if lines else "")
        )
    return completed.stdout


def _print_claude_desktop_config(
    args: argparse.Namespace,
    layout: WorkspaceLayout,
) -> int:
    command, arguments = stdio_entry(layout)
    payload = {
        "mcpServers": {
            args.server_name: {
                "command": command,
                "args": arguments,
            }
        }
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", end="")
    return 0


def _write_mcp_stderr(message: str) -> None:
    if sys.stderr is not None:
        print(message, file=sys.stderr, flush=True)
        return
    try:
        os.write(2, (message + "\n").encode("utf-8"))
    except OSError:
        pass


class _WindowsKillOnCloseJob:
    __slots__ = ("_kernel32", "_handle")

    def __init__(self, kernel32: Any, handle: Any) -> None:
        self._kernel32 = kernel32
        self._handle = handle

    def close(self) -> None:
        try:
            self._kernel32.CloseHandle(self._handle)
        except (AttributeError, OSError):
            pass


def _windows_job_for_child(
    process: subprocess.Popen,
) -> _WindowsKillOnCloseJob | None:
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class _BasicLimitInformation(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _ExtendedLimitInformation(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimitInformation),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    try:
        kernel32 = getattr(ctypes, "WinDLL")(  # noqa: B009
            "kernel32", use_last_error=True
        )
    except (AttributeError, OSError):
        return None
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return None
    information = _ExtendedLimitInformation()
    information.BasicLimitInformation.LimitFlags = 0x2000
    configured = kernel32.SetInformationJobObject(
        job,
        9,
        ctypes.byref(information),
        ctypes.sizeof(information),
    )
    process_handle = wintypes.HANDLE(int(process._handle))  # type: ignore[attr-defined]
    if not configured or not kernel32.AssignProcessToJobObject(job, process_handle):
        kernel32.CloseHandle(job)
        return None
    return _WindowsKillOnCloseJob(kernel32, job)


def _run_mcp_stdio(layout: WorkspaceLayout) -> int:
    """Run pandrator_mcp stdio for managed-local without writing to stdout."""

    python = runtime_python(layout)
    root = application_root(layout)
    unavailable = stdio_unavailable(layout, python)
    if unavailable is not None:
        _write_mcp_stderr(unavailable)
        return 2
    command = [
        str(python),
        "-m",
        "pandrator_mcp",
        "stdio",
        "--target",
        "managed-local",
        "--config",
        str(layout.mcp_configuration),
    ]
    environment = host_process_environment()
    if os.name != "nt":
        try:
            os.chdir(root)
            os.execve(str(python), command, environment)
        except OSError as error:
            _write_mcp_stderr(f"The Pandrator MCP server could not start: {error}")
        return 2
    try:
        process = subprocess.Popen(
            command,
            cwd=str(root),
            env=environment,
            # The packaged Manager has no console. Windows passes the streams on
            # from such a program only when they are named; otherwise the server
            # never hears the assistant, which waits for it for ever.
            stdin=0,
            stdout=1,
            stderr=2,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError as error:
        _write_mcp_stderr(f"The Pandrator MCP server could not start: {error}")
        return 2
    job = _windows_job_for_child(process)
    try:
        return int(process.wait())
    finally:
        if job is not None:
            job.close()


def _print_mcp_host_config(
    args: argparse.Namespace,
    client: ManagerClient,
) -> int:
    """Print a credential-bearing host fragment only after acknowledgement."""

    output = _run_application_mcp(
        client,
        (
            "managed-host-config",
            args.host,
            "--workspace",
            str(client.layout.workspace),
            "--server-name",
            args.server_name,
            "--include-credential",
        ),
    )
    print(output, end="")
    return 0


def _print_mcp_bridge_entry(
    args: argparse.Namespace,
    client: ManagerClient,
) -> int:
    """Print how a program reaches the bridge of this computer, with no key in it.

    The line or entry goes to standard output; what to do with it, to standard error.
    """

    command, arguments = stdio_entry(client.layout)
    bridge = json.loads(
        _run_application_mcp(
            client,
            (
                "bridge-config",
                args.host,
                "--server-name",
                args.server_name,
                "--",
                command,
                *arguments,
            ),
        )
    )
    print(bridge["text"].rstrip("\n"))
    if bridge["file"]:
        print(f"File: {bridge['file']}", file=sys.stderr)
    print(bridge["after"], file=sys.stderr)
    return 0


def _mcp_not_initialised(args: argparse.Namespace, client: ManagerClient) -> str:
    """Say what to start so that the managed assistant target gets written."""

    running: set[str] = set()
    try:
        for service in client.services():
            if (service.get("health") or {}).get("state") in {"healthy", "degraded"}:
                running.add(str(service.get("id")))
    except (ManagerApiError, ManagerUnavailable, requests.RequestException, TypeError):
        pass
    if "pandrator.api" in running and "pandrator.mcp" not in running:
        return (
            "Pandrator is running, but its assistant service is not. Start it with: "
            + _command_line(args.workspace, "runtime-start", "pandrator.mcp")
        )
    return (
        "The managed MCP target has not been initialized; start Pandrator "
        "once, then configure its local paths."
    )


def _configure_mcp_paths(
    args: argparse.Namespace,
    client: ManagerClient,
) -> int:
    """Manage the fixed managed-local target without exposing target internals."""

    configuration = str(client.layout.mcp_configuration)
    if not client.layout.mcp_configuration.is_file():
        raise ValueError(_mcp_not_initialised(args, client))
    prefix = ("target", "--config", configuration)
    if args.mcp_path_command == "list":
        source_payload: dict[str, Any] = json.loads(
            _run_application_mcp(
                client,
                (*prefix, "source-root-list", "managed-local"),
            )
        )
        public_payload: dict[str, Any] = json.loads(
            _run_application_mcp(
                client,
                ("print-config", "--config", configuration),
            )
        )
        managed: dict[str, Any] = next(
            (
                item
                for item in public_payload.get("targets", ())
                if item.get("name") == "managed-local"
            ),
            {},
        )
        _render(
            {
                "source_roots": source_payload.get("source_roots", ()),
                "output_root_configured": bool(managed.get("local_output_root_configured")),
            },
            as_json=True,
        )
        return 0
    command: tuple[str, ...]
    if args.mcp_path_command == "source-add":
        command = (
            *prefix,
            "source-root-add",
            "managed-local",
            str(args.name),
            str(args.path.expanduser().resolve(strict=False)),
        )
        if args.replace:
            command = (*command, "--replace")
    elif args.mcp_path_command == "source-remove":
        command = (
            *prefix,
            "source-root-remove",
            "managed-local",
            str(args.name),
        )
    elif args.mcp_path_command == "output-set":
        command = (
            *prefix,
            "output-root-set",
            "managed-local",
            str(args.path.expanduser().resolve(strict=False)),
        )
    else:
        command = (*prefix, "output-root-clear", "managed-local")
    output = _run_application_mcp(client, command)
    print(output, end="")
    return 0


def _plan_or_change(client: ManagerClient, args: argparse.Namespace) -> Any:
    """``plan``, ``install``, ``update``, ``repair`` and ``remove``."""

    kind = args.operation_kind or OperationKind(args.kind)
    stored: dict[str, Mapping[str, Any]] | None = None
    expected_revision = args.expected_revision
    _check_model_arguments(args, kind)
    names_models = getattr(args, "model", None) or getattr(args, "add_model", None)
    if kind != OperationKind.REMOVE and (args.component or names_models):
        if expected_revision is None:
            # Read before the settings, so a change made elsewhere
            # after this read is a conflict, not stale settings
            # planned over the newer ones.
            expected_revision = int(client.status()["configuration_revision"])
        stored = {}
        for item in client.components():
            current = item.get("desired")
            if isinstance(current, dict):
                stored[str(item["definition"]["id"])] = current
    plan = client.create_plan(
        kind,
        _desired(
            args,
            listed_components_present=kind != OperationKind.REMOVE,
            stored=stored,
            kind=kind,
        ),
        expected_revision=expected_revision,
        idempotency_key=(f"{args.idempotency_key}:plan" if args.idempotency_key else None),
    )
    if args.command == "plan" or not args.yes:
        return plan
    operation = client.submit_operation(
        plan,
        accepted_confirmations=tuple(confirmation.key for confirmation in plan.confirmations),
        idempotency_key=(
            f"{args.idempotency_key}:operation" if args.idempotency_key else str(uuid.uuid4())
        ),
    )
    if kind == OperationKind.UPDATE and "pandrator" in plan.desired:
        _say_when_an_update_counts(client, args)
    return _wait_for_operation(client, operation) if args.wait else operation


def _say_when_an_update_counts(client: ManagerClient, args: argparse.Namespace) -> None:
    """Name the command that is left to a person, if the Manager says what runs."""

    try:
        running = any(
            service.get("id") == "pandrator.api" and service.get("process")
            for service in client.services()
        )
    except (ManagerApiError, ManagerUnavailable, requests.RequestException):
        # The update is accepted already, and its outcome matters more than this.
        return
    if not running:
        print(
            "Pandrator is not running and stays stopped. Start it with: "
            + _command_line(args.workspace, "runtime-start", "pandrator"),
            file=sys.stderr,
        )
    elif getattr(args, "no_restart", False):
        print(
            "Pandrator goes on running the old version until you restart it: "
            + _command_line(args.workspace, "runtime-restart", "pandrator"),
            file=sys.stderr,
        )


def main(argv: list[str] | None = None) -> int:
    # Names of people and folders need not fit the code page of a pipe.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "daemon":
            return run_daemon(
                args.workspace,
                port=args.port,
                register_silero=not args.no_silero,
            )
        if args.command == "autostart":
            adapter = autostart_adapter(WorkspaceLayout.from_value(args.workspace))
            if args.action == "enable":
                payload: Any = adapter.install(activate=not args.no_activate)
            elif args.action == "disable":
                payload = adapter.remove()
            else:
                payload = adapter.status()
            _render(
                {
                    "supported": payload.supported,
                    "installed": payload.installed,
                    "path": payload.path,
                    "message": payload.message,
                    "enabled": payload.enabled,
                    "active": payload.active,
                },
                as_json=args.json,
            )
            return 0

        if args.command == "models":
            return _list_models(args)

        if args.command == "mcp-stdio":
            return _run_mcp_stdio(WorkspaceLayout.from_value(args.workspace))
        if args.command in _INSTALLATION_CREATING_COMMANDS:
            args.workspace = str(workspace_for_folder_choice(args.workspace))
        else:
            selected_layout = WorkspaceLayout.from_value(args.workspace)
            if not selected_layout.database.is_file():
                message = f"There is no Pandrator installation in {selected_layout.root}."
                if folder_holds_installation(selected_layout.workspace):
                    message += (
                        " This folder is itself a Pandrator installation; use "
                        f"its parent folder {selected_layout.workspace.parent} "
                        "with --workspace."
                    )
                raise ValueError(message)

        client = ManagerClient.ensure_running(args.workspace)
        if args.command == "mcp-config":
            if args.host == "claude-desktop":
                return _print_claude_desktop_config(args, client.layout)
            if args.include_credential:
                return _print_mcp_host_config(args, client)
            return _print_mcp_bridge_entry(args, client)
        if args.command == "mcp-paths":
            return _configure_mcp_paths(args, client)
        if args.command == "automation-client":
            if args.automation_client_command == "list":
                payload = client.request(
                    "GET",
                    "/v1/automation/clients",
                ).json()
            else:
                if not args.yes:
                    raise ValueError("Automation-client revocation requires --yes.")
                payload = client.request(
                    "DELETE",
                    (f"/v1/automation/clients/{args.client_id}"),
                    idempotency_key=(args.idempotency_key or str(uuid.uuid4())),
                ).json()
        elif args.command in {"status", "start-manager"}:
            payload = client.status()
        elif args.command == "doctor":
            report = client.doctor().model_dump(mode="json")
            if args.errors_only:
                report["checks"] = [
                    check for check in report["checks"] if check["status"] != "pass"
                ]
            payload = report
        elif args.command == "legacy":
            payload = client.legacy_report()
        elif args.command == "legacy-import":
            inspected = client.legacy_report()
            report = inspected.get("report")
            if not inspected.get("available") or not isinstance(report, dict):
                raise ValueError("No legacy installer configuration was found.")
            digest = str(args.source_digest or report.get("source_digest") or "")
            if digest != str(report.get("source_digest") or ""):
                raise ValueError(
                    "The supplied source digest does not match the current legacy inspection."
                )
            if not args.yes:
                payload = {
                    **inspected,
                    "confirmation_required": True,
                }
            else:
                payload = client.import_legacy(
                    digest,
                    idempotency_key=args.idempotency_key,
                )
        elif args.command == "releases":
            payload = client.releases()
        elif args.command in {"release-plan", "release-update"}:
            try:
                manifest = json.loads(args.manifest.expanduser().read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as error:
                raise ValueError(f"Could not read signed release manifest: {error}") from error
            if not isinstance(manifest, dict):
                raise ValueError("Signed release manifest must be a JSON object.")
            plan = client.create_release_plan(
                manifest,
                expected_revision=args.expected_revision,
                offline=args.offline,
                idempotency_key=(f"{args.idempotency_key}:plan" if args.idempotency_key else None),
            )
            if args.command == "release-plan" or not args.yes or not plan.tasks:
                payload = plan
            else:
                operation = client.submit_operation(
                    plan,
                    accepted_confirmations=tuple(
                        confirmation.key for confirmation in plan.confirmations
                    ),
                    idempotency_key=(
                        f"{args.idempotency_key}:operation"
                        if args.idempotency_key
                        else str(uuid.uuid4())
                    ),
                )
                payload = _wait_for_operation(client, operation) if args.wait else operation
        elif args.command == "uninstall":
            plan = client.create_uninstall_plan(
                expected_revision=args.expected_revision,
                purge_data=args.purge_data,
                export_data=(
                    str(args.export_data.expanduser()) if args.export_data is not None else None
                ),
                idempotency_key=(f"{args.idempotency_key}:plan" if args.idempotency_key else None),
            )
            if not args.yes:
                payload = plan
            else:
                operation = client.submit_operation(
                    plan,
                    accepted_confirmations=tuple(
                        confirmation.key for confirmation in plan.confirmations
                    ),
                    idempotency_key=(
                        f"{args.idempotency_key}:operation"
                        if args.idempotency_key
                        else str(uuid.uuid4())
                    ),
                )
                payload = _wait_for_operation(client, operation) if args.wait else operation
        elif args.command == "stop-manager":
            client.stop_manager()
            payload = {"status": "manager_stopping"}
        elif args.command == "open":
            if args.recovery:
                url = client.recovery_url()
            else:
                app_service = next(
                    (
                        service
                        for service in client.services()
                        if service["id"] == "pandrator.api"
                        and (service.get("health") or {}).get("state") in {"healthy", "degraded"}
                    ),
                    None,
                )
                url = (
                    app_service["endpoint"]
                    if app_service and app_service.get("endpoint")
                    else client.recovery_url()
                )
            opened = open_desktop_url(url)
            payload = {"url": url, "browser_opened": bool(opened)}
        elif args.command == "list":
            payload = client.components()
        elif args.command in {"plan", "install", "update", "repair", "remove"}:
            payload = _plan_or_change(client, args)
        elif hasattr(args, "runtime_action"):
            if not _may_interrupt(client, args):
                print("Nothing was stopped.", file=sys.stderr)
                return 1
            payload = client.runtime(
                args.runtime_action,
                tuple(args.services),
                idempotency_key=args.idempotency_key,
            )
        elif args.command == "operations":
            payload = client.request("GET", "/v1/operations").json()["items"]
            if args.active:
                terminal = {value.value for value in TERMINAL_OPERATION_STATES}
                payload = [
                    operation for operation in payload if operation.get("state") not in terminal
                ]
        elif args.command == "operation":
            payload = client.request(
                "GET",
                f"/v1/operations/{args.operation_id}",
            ).json()
        elif args.command == "cancel":
            payload = client.request(
                "POST",
                f"/v1/operations/{args.operation_id}/cancel",
                json_payload={},
                idempotency_key=args.idempotency_key or str(uuid.uuid4()),
            ).json()
        else:  # pragma: no cover - argparse prevents this
            parser.error("Unknown command.")
            return 2
        if _unconfirmed_change(args) and not args.json:
            print(
                describe_plan(
                    payload.model_dump(mode="json") if hasattr(payload, "model_dump") else payload
                )
            )
            return 0
        _render(payload, as_json=args.json)
        if isinstance(payload, OperationRecord):
            # Only a command that waited sees an end other than success.
            if payload.state == OperationState.RECOVERY_REQUIRED:
                return 3
            if payload.state in {OperationState.FAILED, OperationState.CANCELLED}:
                return 2
            if (
                payload.kind
                in {
                    OperationKind.INSTALL,
                    OperationKind.UPDATE,
                    OperationKind.REPAIR,
                }
                and getattr(args, "wait", False)
                and payload.state == OperationState.SUCCEEDED
                and isinstance(payload.recovery.get("failed_start"), dict)
            ):
                print(
                    "Pandrator did not start; run 'pandrator-manager start' "
                    "to try again or open the setup and recovery page.",
                    file=sys.stderr,
                )
                return 1
        if isinstance(payload, dict):
            outcome = str(payload.get("status") or "")
            if outcome == "recovery_required":
                return 3
            if outcome in {
                "failed",
                "cleanup_interrupted",
                "succeeded_with_cleanup_residue",
            }:
                return 2
        return 0
    except ProductUninstalled as error:
        _render(error.status, as_json=args.json)
        if _command_changes_something(args):
            if not args.json:
                print(
                    "Pandrator has been uninstalled from this workspace.",
                    file=sys.stderr,
                )
            return 2
        return 0
    except (requests.RequestException, ConnectionError, TimeoutError) as error:
        return _no_answer(args, error)
    except (
        ManagerError,
        ManagerApiError,
        ManagerUnavailable,
        ValidationError,
        ValueError,
        KeyError,
    ) as error:
        details = error.details if isinstance(error, ManagerApiError) else {}
        names = sorted(
            {*details.get("known_component_ids", ()), *details.get("known_service_ids", ())}
        )
        if args.json:
            code = (
                error.payload.get("error", {}).get("code", "manager_error")
                if isinstance(error, ManagerApiError)
                else getattr(error, "code", "invalid_request")
            )
            print(
                json.dumps(
                    {
                        "error": {
                            "code": code,
                            "message": str(error),
                            **({"details": details} if details else {}),
                        }
                    },
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
        else:
            print(f"Error: {error}", file=sys.stderr)
            if names:
                print("Use one of these:", file=sys.stderr)
                for name in names:
                    print(f"  {name}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
