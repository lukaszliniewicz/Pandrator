"""Read-only host checks repeated at plan and execution boundaries."""

from __future__ import annotations

import os
import shutil
import socket
from pathlib import Path
from urllib.parse import urlsplit

from .artifacts import ArtifactDownloader, ArtifactSpec
from .components import ComponentRegistry
from .components import host as host_probe
from .components.host import (
    detect_compute,
    parse_glibc_version,
    require_compute_available,
    resolve_auto_compute,
)
from .components.slots import active_component_path, component_container
from .context import ManagerContext
from .environments import pixi_asset_for
from .errors import ManagerError
from .models import (
    ComputeVariant,
    DesiredComponentState,
    PreflightCheck,
    SizeProvenance,
    TaskSpec,
)
from .sizes import _approximate_size
from .tls import CA_ENVIRONMENT_KEYS, select_ca_bundle

_RESERVED_DISK_BYTES = 512 * 1024 * 1024
_REVISION_LENGTH = 40


def _size(value: int) -> str:
    return _approximate_size(value) if value else "0 B"


def long_for_windows(versions: str, *, own_python: bool) -> bool:
    """Whether files under ``versions`` come near what Windows can load.

    Windows loads no library whose path has about 255 characters. The longest
    in an engine's Python environment is one of spaCy's in Kokoro, 127
    characters below the installed revision.
    """
    return len(versions) + 1 + _REVISION_LENGTH + (127 if own_python else 60) >= 250


class HostPreflight:
    def __init__(
        self,
        context: ManagerContext,
        registry: ComponentRegistry,
    ) -> None:
        self.context = context
        self.registry = registry

    @staticmethod
    def _port_available(port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            if os.name == "nt":
                listener.setsockopt(
                    socket.SOL_SOCKET,
                    socket.SO_EXCLUSIVEADDRUSE,
                    1,
                )
            try:
                listener.bind(("127.0.0.1", port))
            except OSError:
                return False
        return True

    def _headroom(
        self,
        tasks: tuple[TaskSpec, ...],
        estimate: int,
        free: int,
    ) -> PreflightCheck:
        """Refuse what cannot fit, and warn when it only just does.

        An installed engine that is built from source is estimated at its whole
        size although much of it is there already, so such a plan only warns.
        """

        replaces_engine = any(
            task.kind in {"stage_component", "stage_crispasr", "stage_text_recognition"}
            and task.component_id is not None
            and active_component_path(self.context.layout, task.component_id) is not None
            for task in tasks
        )
        choosable = any(
            task.kind == "stage_audio_cpp" and task.estimated_download_bytes for task in tasks
        )
        folder = self.context.layout.root
        missing = max(0, estimate - free)
        wanted = max(int(estimate * 1.15), estimate + _RESERVED_DISK_BYTES)
        needs = f"this needs about {_size(estimate)} and {_size(free)} is free."
        remedy = f"Free up about {_size(missing)}" + (
            " or choose a smaller model." if choosable else ", then try again."
        )
        if missing and not replaces_engine:
            status, message = "error", f"Not enough space in {folder}: {needs} {remedy}"
        elif missing:
            status, message = (
                "warning",
                (
                    f"Space may run out in {folder}: {needs} An update often needs less, "
                    f"because part of it is installed already."
                ),
            )
        elif free < wanted:
            status, message = "warning", f"Space is tight in {folder}: {needs}"
        else:
            status, message = "pass", "There is enough free disk space."
        return PreflightCheck(
            code="disk.headroom",
            status=status,
            message=message,
            details={
                "free_bytes": free,
                "estimated_operation_bytes": estimate,
                "reserved_bytes": _RESERVED_DISK_BYTES,
                "estimate_is_approximate": any(
                    self.registry.definition(str(task.component_id)).size_provenance
                    == SizeProvenance.ESTIMATE
                    for task in tasks
                    if task.component_id
                ),
                "workspace": str(folder),
                "missing_bytes": missing,
            },
        )

    def evaluate(
        self,
        *,
        desired: dict[str, DesiredComponentState],
        tasks: tuple[TaskSpec, ...],
        additional_disk_bytes: int = 0,
    ) -> tuple[PreflightCheck, ...]:
        checks: list[PreflightCheck] = []
        if (
            any(task.id == "pandrator:activate" for task in tasks)
            and (self.context.layout.data / "restore" / "ready.json").is_file()
        ):
            # The update starts Pandrator, which would put the restore in place
            # halfway through: let that happen by itself first.
            checks.append(
                PreflightCheck(
                    code="library.restore_waiting",
                    status="error",
                    message=(
                        "A restored library waits to take its place. "
                        "Restart Pandrator first, then update it."
                    ),
                )
            )
        detected_compute = detect_compute(self.context)
        mutating_components = {str(task.component_id) for task in tasks if task.component_id}
        estimated_disk = sum(task.estimated_disk_bytes for task in tasks) + max(
            0, int(additional_disk_bytes)
        )
        try:
            free_disk = shutil.disk_usage(self.context.layout.root).free
        except OSError as error:
            checks.append(
                PreflightCheck(
                    code="disk.inspect",
                    status="error",
                    message="Available workspace disk space could not be inspected.",
                    details={"error_type": type(error).__name__},
                )
            )
        else:
            checks.append(self._headroom(tasks, estimated_disk, free_disk))
        if any(task.kind == "stage_component" for task in tasks) and not any(
            task.estimated_download_bytes or task.estimated_disk_bytes for task in tasks
        ):
            checks.append(
                PreflightCheck(
                    code="estimate.unavailable",
                    status="warning",
                    message=(
                        "This source-backed component does not yet publish a "
                        "complete download and installed-size estimate."
                    ),
                )
            )

        for key in CA_ENVIRONMENT_KEYS:
            value = str(self.context.environment.get(key) or "").strip()
            if not value:
                continue
            candidate = Path(value).expanduser()
            checks.append(
                PreflightCheck(
                    code=f"tls.{key.lower()}",
                    status="pass" if candidate.is_file() else "error",
                    message=(
                        f"{key} points to a readable CA bundle."
                        if candidate.is_file()
                        else f"{key} points to a missing CA bundle."
                    ),
                    details={"path": str(candidate.resolve(strict=False))},
                )
            )
        if any(
            task.kind in {"stage_component", "stage_audio_cpp", "stage_text_recognition"}
            for task in tasks
        ):
            try:
                ca_bundle = select_ca_bundle(self.context.environment)
            except ManagerError as error:
                checks.append(
                    PreflightCheck(
                        code="tls.ca_bundle",
                        status="error",
                        message=error.message,
                        details=dict(error.details or {}),
                    )
                )
            else:
                checks.append(
                    PreflightCheck(
                        code="tls.ca_bundle",
                        status="pass",
                        message=("A verified CA bundle is available for secure source downloads."),
                        details=dict(ca_bundle.diagnostic_payload()),
                    )
                )

        stopped_components = {
            str(task.component_id)
            for task in tasks
            if task.kind == "stop_service" and task.component_id
        }
        checked_ports: set[int] = set()
        required_tools = {
            tool
            for component_id in mutating_components
            for tool in self.registry.definition(component_id).required_runtime_tools
        }
        if "pixi" in required_tools:
            try:
                asset = pixi_asset_for(
                    self.context.system,
                    self.context.architecture,
                )
            except ManagerError as error:
                checks.append(
                    PreflightCheck(
                        code="runtime.pixi",
                        status="error",
                        message=str(error),
                        details=dict(error.details or {}),
                    )
                )
            else:
                checks.append(
                    PreflightCheck(
                        code="runtime.pixi",
                        status="pass",
                        message="A qualified Pixi bootstrap is available.",
                        details={
                            "system": asset.system,
                            "architecture": asset.architecture,
                        },
                    )
                )
        for component_id in sorted(mutating_components):
            definition = self.registry.definition(component_id)
            selected_desired = desired.get(component_id)
            if selected_desired is not None and selected_desired.present:
                effective_compute = (
                    resolve_auto_compute(
                        self.context,
                        definition,
                        detected=detected_compute,
                    )
                    if selected_desired.compute == ComputeVariant.AUTO
                    else selected_desired.compute
                )
                try:
                    require_compute_available(
                        self.context,
                        definition,
                        effective_compute,
                        detected=detected_compute,
                    )
                except ValueError as error:
                    checks.append(
                        PreflightCheck(
                            code=f"compute.{component_id}",
                            status="error",
                            message=str(error),
                            details={
                                "compute": effective_compute.value,
                                "requested_compute": selected_desired.compute.value,
                                "effective_compute": effective_compute.value,
                            },
                        )
                    )
                else:
                    checks.append(
                        PreflightCheck(
                            code=f"compute.{component_id}",
                            status="pass",
                            message=(
                                (
                                    f"{definition.label} automatic selection "
                                    f"resolved to {effective_compute.value.upper()}."
                                )
                                if selected_desired.compute == ComputeVariant.AUTO
                                else (
                                    f"{definition.label} can use {effective_compute.value.upper()}."
                                )
                            ),
                            details={
                                "compute": effective_compute.value,
                                "requested_compute": selected_desired.compute.value,
                                "effective_compute": effective_compute.value,
                            },
                        )
                    )
            if os.name == "nt":
                versions = str(component_container(self.context.layout, component_id) / "versions")
                if long_for_windows(versions, own_python=bool(definition.required_runtime_tools)):
                    checks.append(
                        PreflightCheck(
                            code=f"path.{component_id}",
                            status="warning",
                            message=(
                                f"The path of this folder is long for {definition.label} "
                                "on Windows. If its installation fails, install "
                                "Pandrator in a folder with a shorter path."
                            ),
                            details={"folder_length": len(str(self.context.layout.root))},
                        )
                    )
            if definition.default_port and definition.default_port not in checked_ports:
                checked_ports.add(definition.default_port)
                available = self._port_available(definition.default_port)
                port = definition.default_port
                checks.append(
                    PreflightCheck(
                        code=f"port.{port}",
                        status=("pass" if available else "warning"),
                        message=(
                            f"Port {port} is available."
                            if available
                            else (
                                f"Port {port}, which {definition.label} uses, is in use. "
                                "Pandrator Manager stops its own program there first. If "
                                "another program has the port, close it or restart the "
                                "computer, then try again."
                                if component_id in stopped_components
                                else (
                                    f"Port {port}, which {definition.label} uses, is in use "
                                    "by another program. Close that program or restart the "
                                    "computer, then try again."
                                )
                            )
                        ),
                        details={"port": port},
                    )
                )

        for task in tasks:
            if task.kind != "stage_component":
                continue
            source = str(task.inputs.get("repo_url") or "").strip()
            local_source = Path(source).expanduser()
            parsed = urlsplit(source)
            if source and local_source.is_dir():
                checks.append(
                    PreflightCheck(
                        code=f"source.{task.component_id}",
                        status="warning",
                        message=(
                            "This plan uses a local development repository and "
                            "is not a production release installation."
                        ),
                        details={"transport": "local"},
                    )
                )
            elif parsed.scheme.lower() == "https" and parsed.hostname:
                checks.append(
                    PreflightCheck(
                        code=f"source.{task.component_id}",
                        status="pass",
                        message=(
                            "The component will be cloned over HTTPS and "
                            "activated side-by-side at the exact retrieved commit."
                        ),
                        details={"transport": "https"},
                    )
                )
            else:
                checks.append(
                    PreflightCheck(
                        code=f"source.{task.component_id}",
                        status="error",
                        message=(
                            "Component sources must be an HTTPS repository or "
                            "an existing local development repository."
                        ),
                    )
                )

        for task in tasks:
            if task.kind != "stage_audio_cpp":
                continue
            assets = task.inputs.get("assets")
            checks.append(
                PreflightCheck(
                    code=f"source.{task.component_id}",
                    status="pass" if isinstance(assets, list) and assets else "error",
                    message=(
                        "The pinned audio.cpp runtime archives will be downloaded "
                        "over HTTPS and verified before activation."
                        if isinstance(assets, list) and assets
                        else "The audio.cpp runtime archive contract is missing."
                    ),
                    details={
                        "transport": "https",
                        "assets": [
                            str(item.get("filename")) for item in assets if isinstance(item, dict)
                        ]
                        if isinstance(assets, list)
                        else [],
                    },
                )
            )
            if task.inputs.get("tools_skipped"):
                checks.append(
                    PreflightCheck(
                        code=f"tools.{task.component_id}",
                        status="warning",
                        message=(
                            "Music, voice separation and word timing need a newer "
                            "Linux on this card's version. Speech is installed "
                            "without them; Ubuntu 24.04, Debian 13 or Fedora 39 or "
                            "newer can have them."
                        ),
                    )
                )
            floors = []
            if isinstance(assets, list):
                # The floor is the server's; the tools archive is left out on
                # a system that cannot run it.
                floors = [
                    str(item["minimum_glibc"])
                    for item in assets
                    if isinstance(item, dict)
                    and item.get("minimum_glibc")
                    and item.get("kind") != "tools"
                ]
            if not floors:
                # Windows archives carry no C library floor, so no check.
                continue
            floor_parts = parse_glibc_version(max(floors, key=parse_glibc_version))
            floor_text = ".".join(str(part) for part in floor_parts)
            version = str(task.inputs.get("version") or "")
            # Read the host at call time so a plan and its execution recheck
            # the machine that is actually running, and tests can patch it.
            detected_glibc = host_probe.host_glibc_version()
            detected_text = (
                ".".join(str(part) for part in detected_glibc)
                if detected_glibc is not None
                else None
            )
            if detected_glibc is None:
                status = "warning"
                message = (
                    "Could not read this system's C library version; audio.cpp "
                    f"{version} needs glibc {floor_text} or newer."
                )
            elif detected_glibc < floor_parts:
                status = "error"
                message = (
                    f"audio.cpp {version} needs glibc {floor_text} or newer; this "
                    f"system has glibc {detected_text}. Ubuntu 24.04, Debian 13 and "
                    "Fedora 39 or newer have it."
                )
            else:
                status = "pass"
                message = f"glibc {detected_text} meets audio.cpp's floor of {floor_text}."
            checks.append(
                PreflightCheck(
                    code=f"glibc.{task.component_id}",
                    status=status,
                    message=message,
                    details={
                        "minimum_glibc": floor_text,
                        "host_glibc": detected_text,
                    },
                )
            )

        for component_id, selected in desired.items():
            if not (selected.present and bool(selected.options.get("offline"))):
                continue
            component_tasks = tuple(
                task
                for task in tasks
                if task.component_id == component_id
                and task.kind
                in {
                    "stage_component",
                    "stage_audio_cpp",
                    "stage_crispasr",
                    "stage_text_recognition",
                }
            )
            if not component_tasks:
                continue
            if component_id == "crispasr":
                raw_asset = component_tasks[0].inputs.get("asset")
                cached = False
                if isinstance(raw_asset, dict):
                    try:
                        filename = str(raw_asset["filename"])
                        specification = ArtifactSpec(
                            url=str(raw_asset["url"]),
                            sha256=str(raw_asset["sha256"]),
                            filename=filename,
                        )
                        if (
                            filename
                            and filename not in {".", ".."}
                            and "/" not in filename
                            and "\\" not in filename
                            and Path(filename).name == filename
                        ):
                            candidate = (
                                self.context.layout.cache / "artifacts" / "crispasr" / filename
                            )
                            cached = ArtifactDownloader.matches(candidate, specification)
                    except (KeyError, TypeError, ValueError):
                        pass
                checks.append(
                    PreflightCheck(
                        code="offline.crispasr",
                        status="pass" if cached else "error",
                        message=(
                            "The exact CrispASR runtime is available in the manager cache."
                            if cached
                            else "Offline CrispASR installation requires the exact verified "
                            "runtime in the manager cache."
                        ),
                    )
                )
                continue
            if component_id != "audio_cpp":
                checks.append(
                    PreflightCheck(
                        code=f"offline.{component_id}",
                        status="error",
                        message=(
                            "Offline installation is unavailable until this "
                            "component has a verified artifact in the manager cache."
                        ),
                    )
                )
                continue
            task = component_tasks[0]
            assets = task.inputs.get("assets")
            missing: list[str] = []
            if not isinstance(assets, list):
                missing.append("runtime asset contract")
            else:
                for raw_asset in assets:
                    if not isinstance(raw_asset, dict):
                        missing.append("invalid runtime asset")
                        continue
                    try:
                        filename = str(raw_asset["filename"])
                        specification = ArtifactSpec(
                            url=str(raw_asset["url"]),
                            sha256=str(raw_asset["sha256"]),
                            filename=filename,
                        )
                    except (KeyError, TypeError, ValueError):
                        missing.append("invalid runtime asset")
                        continue
                    candidate = self.context.layout.cache / "artifacts" / "audio_cpp" / filename
                    if not ArtifactDownloader.matches(candidate, specification):
                        missing.append(filename)
            checks.append(
                PreflightCheck(
                    code="offline.audio_cpp",
                    status="error",
                    message=(
                        "Offline audio.cpp installation is not yet supported. "
                        "Pandrator verifies the runtime and immutable model payloads, "
                        "but the Manager does not yet cache model packages for offline "
                        "reuse, so the selected models still require an online fetch."
                        + (
                            " Missing or invalid runtime archives: " + ", ".join(missing)
                            if missing
                            else ""
                        )
                    ),
                    details={
                        "missing": missing,
                        "runtime_cache_complete": not missing,
                        "model_cache_supported": False,
                    },
                )
            )
        return tuple(checks)

    @staticmethod
    def require_success(checks: tuple[PreflightCheck, ...]) -> None:
        failures = [check for check in checks if check.status == "error"]
        if not failures:
            return
        raise ManagerError(
            "preflight_failed",
            " ".join(
                ["This computer is not ready for this.", *(check.message for check in failures)]
            ),
            {"checks": [check.model_dump(mode="json") for check in failures]},
            409,
        )
