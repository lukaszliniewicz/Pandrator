"""Native archive and model staging without per-instance state."""

from __future__ import annotations

import errno
import json
import logging
import os
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psutil

from ..artifacts.download import ArtifactDownloader, ArtifactSpec
from ..artifacts.extract import SafeExtractor
from ..components.audiocpp import (
    AUDIO_CPP_MODEL_REVISION,
    AUDIO_CPP_VERSION,
    TOOLS_DIRECTORY,
    TOOLS_KIND,
    AudioCppModelPackage,
    backend_has_device,
    component_download_bytes,
    component_packages,
    list_devices,
    model_package,
    server_config,
)
from ..components.audiocpp_espeak import (
    espeak_download_bytes,
    espeak_ready,
    espeak_session_options,
    prepare_espeak,
)
from ..components.audiocpp_kokoro import (
    kokoro_japanese_download_bytes,
    kokoro_japanese_ready,
    prepare_kokoro_japanese,
)
from ..components.audiocpp_reuse import reuse_verified_package
from ..components.audiocpp_server_options import (
    keep_unreadable_settings,
    keep_user_settings,
    written_options,
    written_settings,
)
from ..components.crispasr import CRISPASR_VERSION
from ..components.kept_downloads import drop as drop_kept_download
from ..components.kept_downloads import keep_packages, kept_slot
from ..components.slots import active_component_path
from ..computer import free_bytes
from ..control_files import atomic_json as _atomic_json
from ..control_files import move_path, remove_tree
from ..errors import CancellationRequested
from ..failures import RETRY_DELAYS, is_transient, name_download
from ..models import TaskSpec
from ..processes.runner import CommandRunner, CommandSpec
from ..processes.written_bytes import WrittenBytes
from ..runtime_specs import application_pixi_environment, python_command
from ..sizes import _approximate_size, _arrived_size
from ..tls import select_ca_bundle
from .contracts import OperationTaskContext, UnsupportedTask
from .source_tasks import ComponentSourceTasks
from .task_files import _sha256_file

# Stands in for a runtime archive's size in plans made before it was recorded.
_UNKNOWN_ARCHIVE_BYTES = 100 * 1024 * 1024
# A model download is given up when it writes nothing for ten minutes. The
# limit for one package as a whole is only a safety net.
_MODEL_STALL_SECONDS = 10 * 60
_MODEL_LIMIT_SECONDS = 24 * 60 * 60
_MODEL_TICK_SECONDS = 2.0


def _going_on_progress(
    execution: OperationTaskContext,
    saved: int,
    whole: int | None,
    *,
    before: int = 0,
    total: int | None = None,
) -> None:
    """Say once that a download is continuing from what is already on disk."""

    fraction = (
        (before + whole * min(saved / whole, 1.0)) / total
        if whole and total
        else (min(saved / whole, 1.0) if whole else None)
    )
    execution.report_progress(
        fraction,
        f"Going on at {_arrived_size(saved, whole)}",
    )


def _folder_bytes(folder: Path) -> int:
    total = 0
    try:
        for entry in os.scandir(folder):
            try:
                if entry.is_dir(follow_symlinks=False):
                    total += _folder_bytes(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
            except OSError:
                continue
    except OSError:
        return 0
    return total


def _move_or_copy(source: Path, destination: Path) -> None:
    """Move an unpacked path into the slot; copy only across drives."""

    try:
        os.replace(source, destination)
    except OSError:
        if source.is_dir():
            shutil.copytree(source, destination)
        else:
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)


def _partial_folders(models_root: Path, package: AudioCppModelPackage) -> list[Path]:
    # model_manager_v2 downloads into a hidden folder beside the destination.
    return list(models_root.glob(f".{package.target_directory.replace('/', '_')}.*"))


def _package_bytes_on_disk(models_root: Path, package: AudioCppModelPackage) -> int:
    """Bytes of one package written so far, in place or in the installer's folder."""

    total = 0
    try:
        paths = [
            *package.required_paths(models_root),
            *(
                path
                for folder in _partial_folders(models_root, package)
                for path in folder.rglob("*")
            ),
        ]
        for path in paths:
            if path.is_file():
                total += path.stat().st_size
    except OSError:
        # Files move while they are read; the next look catches up.
        pass
    return total


def _install_tools(archive_root: Path, slot: Path) -> None:
    """Copy only the command-line program, its libraries and licence into the slot."""

    program = archive_root / "audiocpp_cli"
    if not program.is_file():
        raise RuntimeError("The verified audio.cpp tools archive had no audiocpp_cli.")
    destination = slot / TOOLS_DIRECTORY
    destination.mkdir(parents=True, exist_ok=True)
    for source in (program, *archive_root.glob("*.so*"), *archive_root.glob("LICENSE*")):
        if source.is_file():
            _move_or_copy(source, destination / source.name)
    installed = destination / "audiocpp_cli"
    installed.chmod(installed.stat().st_mode | 0o755)


class ComponentStagingTasks(ComponentSourceTasks):
    """Component archive and model tasks without per-instance state."""

    def _execute_stage_crispasr(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> dict:
        """Acquire, extract, and probe the exact pinned native runtime."""

        execution.check_cancelled()
        definition = self._definition(execution, task)
        raw_asset = task.inputs.get("asset")
        if not isinstance(raw_asset, dict):
            raise UnsupportedTask("The CrispASR asset contract is missing.")
        try:
            filename = str(raw_asset["filename"])
            specification = ArtifactSpec(
                url=str(raw_asset["url"]),
                sha256=str(raw_asset["sha256"]),
                filename=filename,
            )
        except (KeyError, TypeError, ValueError) as error:
            raise UnsupportedTask("The CrispASR asset contract is invalid.") from error
        if (
            not filename
            or filename in {".", ".."}
            or "/" in filename
            or "\\" in filename
            or Path(filename).name != filename
        ):
            raise UnsupportedTask("The CrispASR asset filename is not a safe cache basename.")

        target = self._staging_source(execution, definition.id)
        executable_name = "crispasr.exe" if os.name == "nt" else "crispasr"
        existing_executable = target / executable_name
        if (
            target.is_dir()
            and (target / "install.json").is_file()
            and existing_executable.is_file()
        ):
            return {
                "staged_path": str(target),
                "revision": (
                    f"crispasr-{CRISPASR_VERSION}-{task.inputs.get('effective_compute') or 'cpu'}"
                ),
                "reused": True,
            }

        staging_root = target.parent
        execution.context.layout.require_within(
            staging_root,
            roots=(execution.context.layout.staging,),
        )
        if staging_root.exists():
            shutil.rmtree(staging_root)
        staging_root.mkdir(parents=True, exist_ok=True)

        cache_path = execution.context.layout.cache / "artifacts" / "crispasr" / filename
        # Persisted plans from before the explicit flag retain it in resolved options.
        resolved = task.inputs.get("resolved")
        options = resolved.get("options") if isinstance(resolved, dict) else None
        offline = bool(task.inputs.get("offline")) or (
            isinstance(options, dict) and bool(options.get("offline"))
        )
        declared_size = int(raw_asset.get("size_bytes") or specification.size_bytes or 0)

        def download_progress(
            written: int,
            declared: int | None,
            *,
            whole_size: int = declared_size,
        ) -> None:
            whole = declared or whole_size
            fraction = min(written / whole, 1.0) if whole else None
            execution.report_progress(
                fraction,
                f"Downloading {definition.label}: {_arrived_size(written, whole)}",
            )

        going_on_shown = False

        def resumed(saved: int, declared: int | None) -> None:
            nonlocal going_on_shown
            if going_on_shown:
                return
            going_on_shown = True
            _going_on_progress(execution, saved, declared or declared_size)

        selected = ArtifactDownloader(
            cancellation=execution.cancellation,
            environment=execution.context.environment,
            on_progress=download_progress,
            on_resume=resumed,
        ).download(specification, cache_path, offline=offline)
        unpacked = staging_root / "unpacked"
        SafeExtractor().extract(selected, unpacked)
        executable = next(
            (candidate for candidate in unpacked.rglob(executable_name) if candidate.is_file()),
            None,
        )
        if executable is None:
            raise RuntimeError(f"The verified CrispASR archive did not contain {executable_name}.")
        _move_or_copy(executable.parent, target)
        staged_executable = target / executable_name
        if os.name != "nt":
            staged_executable.chmod(staged_executable.stat().st_mode | 0o755)
        probe = CommandRunner(
            cancellation=execution.cancellation,
            base_environment=execution.context.environment,
        ).run(
            CommandSpec(
                argv=(str(staged_executable), "--version"),
                cwd=target,
                timeout_seconds=30,
                label="crispasr-version",
            )
        )
        version_output = "\n".join((probe.stdout, probe.stderr))
        if f"version       : {CRISPASR_VERSION}" not in version_output:
            raise RuntimeError("The verified CrispASR binary reported an unexpected version.")
        _atomic_json(
            target / "install.json",
            {
                "version": CRISPASR_VERSION,
                "requested_backend": str(task.inputs.get("requested_compute") or "auto"),
                "effective_backend": str(task.inputs.get("effective_compute") or "cpu"),
                "runtime_variant": str(raw_asset.get("runtime_variant") or "cpu"),
                "compiled_backends": list(raw_asset.get("compiled_backends") or ()),
                "asset": filename,
                "sha256": specification.sha256,
                "default_model": (
                    (task.inputs.get("resolved") or {})
                    .get("options", {})
                    .get("engine", "parakeet-tdt-0.6b-v3")
                ),
                "default_quantization": (
                    (task.inputs.get("resolved") or {}).get("quantization") or "q8_0"
                ),
            },
        )
        shutil.rmtree(unpacked)
        execution.check_cancelled()
        return {
            "staged_path": str(target),
            "revision": (
                f"crispasr-{CRISPASR_VERSION}-{task.inputs.get('effective_compute') or 'cpu'}"
            ),
            "reused": False,
            "asset_path": str(selected),
        }

    @staticmethod
    def _safe_archive_filename(filename: str, label: str) -> None:
        if (
            not filename
            or filename in {".", ".."}
            or "/" in filename
            or "\\" in filename
            or Path(filename).name != filename
        ):
            raise UnsupportedTask(f"The {label} archive filename is not a safe cache basename.")

    @staticmethod
    def _merge_model_package_provenance(
        marker: Path,
        package: AudioCppModelPackage,
    ) -> None:
        package_id = package.id
        payload: dict[str, Any] = {}
        if marker.is_file():
            try:
                selected = json.loads(marker.read_text(encoding="utf-8"))
            except (OSError, TypeError, ValueError, json.JSONDecodeError) as error:
                raise RuntimeError(
                    f"audio.cpp model package marker for {package_id} is invalid."
                ) from error
            if not isinstance(selected, dict):
                raise RuntimeError(f"audio.cpp model package marker for {package_id} is invalid.")
            payload = selected
        payload.update(
            {
                "package_id": package_id,
                "provenance": {
                    "manager": "audio.cpp tools/model_manager_v2.py",
                    "repository": package.repository,
                    "revision": package.revision,
                    "requested_revision": package.revision,
                    "digest_verified": True,
                    "sha256": dict(zip(package.files, package.sha256, strict=True)),
                },
            }
        )
        _atomic_json(marker, payload)

    @staticmethod
    def _pin_audio_cpp_model_specs(
        specs_root: Path,
        packages: list[AudioCppModelPackage],
    ) -> None:
        """Override selected upstream package specs with our immutable revision."""

        remaining = {package.id for package in packages}
        packages_by_id = {package.id: package for package in packages}
        for path in sorted(specs_root.glob("*.json")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, json.JSONDecodeError) as error:
                raise RuntimeError(f"Invalid audio.cpp model spec: {path.name}.") from error
            entries = payload.get("packages") if isinstance(payload, dict) else None
            if not isinstance(entries, list):
                continue
            if (
                payload.get("family") == "kitten_tts2"
                and "kitten_tts2_q8_0" in remaining
                and not any(
                    isinstance(entry, dict) and entry.get("id") == "kitten_tts2_q8_0"
                    for entry in entries
                )
            ):
                # Upstream removed this ID when publishing the new exports.
                # Its pinned legacy GGUF remains compatible with the native
                # loader; preserve saved selections without replacing weights.
                legacy = packages_by_id["kitten_tts2_q8_0"]
                entries.append(
                    {
                        "id": legacy.id,
                        "display_name": legacy.label or legacy.id,
                        "format": "gguf",
                        "precision": legacy.precision,
                        "default": False,
                    }
                )
            changed = False
            for entry in entries:
                if not isinstance(entry, dict) or entry.get("id") not in remaining:
                    continue
                download = entry.get("download")
                if download is None:
                    download = {}
                    entry["download"] = download
                if not isinstance(download, dict):
                    raise RuntimeError(f"Invalid audio.cpp download spec for {entry.get('id')}.")
                package = packages_by_id[str(entry["id"])]
                download.update(
                    {
                        "kind": package.download_kind,
                        "repo": package.repository,
                        "revision": package.revision,
                    }
                )
                # model_manager_v2 reads file layout from the package, not
                # from its nested download connection settings.
                entry.update(
                    {
                        "files": list(
                            package.download_files
                            or tuple(f"{package.target_directory}/{path}" for path in package.files)
                        ),
                        "strip_prefix": package.strip_prefix
                        if package.download_files
                        else package.target_directory,
                        "target_directory": package.target_directory,
                    }
                )
                remaining.remove(package.id)
                changed = True
            if changed:
                _atomic_json(path, payload)
        if remaining:
            raise RuntimeError(
                "The verified audio.cpp archive did not contain model specs for: "
                + ", ".join(sorted(remaining))
                + "."
            )

    @staticmethod
    def _run_download(
        execution: OperationTaskContext,
        command: CommandSpec,
        progress: Callable[[subprocess.Popen | None], int],
        name: str,
        *,
        clean: Callable[[], None] = lambda: None,
    ) -> None:
        """Run a command that downloads, three times in all if the connection drops.

        ``clean`` removes what a killed attempt left behind.
        """

        runner = CommandRunner(
            cancellation=execution.cancellation,
            base_environment=execution.context.environment,
            on_tick=progress,
            tick_seconds=_MODEL_TICK_SECONDS,
        )
        for delay in (*RETRY_DELAYS, None):
            progress(None)
            try:
                runner.run(command)
                return
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
                if not is_transient(error):
                    raise
                clean()
                if delay is None:
                    name_download(error, name)
                    raise
                # The engine never lets progress go back, so 0 only changes the text.
                execution.report_progress(
                    0.0, f"The download of {name} stopped. Trying again in {delay:g} seconds"
                )
                deadline = time.monotonic() + delay
                while time.monotonic() < deadline:
                    execution.check_cancelled()
                    time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))

    def _execute_download_sentence_model(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> dict:
        """Fetch the model that finds sentences at the end of a first start.

        It is optional: Pandrator still prepares texts with its rules when the
        model is absent, and fetches it with the first narration.
        """

        from ..components.builtin import (
            SENTENCE_MODEL_DOWNLOAD_BYTES,
            SENTENCE_MODEL_FILES,
        )

        layout = execution.context.layout
        try:
            command = python_command(layout)
            cache_setting = execution.context.environment.get("HF_HUB_CACHE")
            cache = Path(cache_setting) if cache_setting else (layout.cache / "huggingface" / "hub")
            cache.mkdir(parents=True, exist_ok=True)
            baseline = _folder_bytes(cache)
            environment = {
                **application_pixi_environment(layout),
                "SSL_CERT_FILE": str(select_ca_bundle(execution.context.environment).path),
                "HF_HUB_DISABLE_TELEMETRY": "1",
            }
            lines = [
                "from huggingface_hub import hf_hub_download",
                f"cache_dir = {str(cache)!r}",
                "for repo_id, filename, revision in (",
            ]
            for repository, filename, revision, _size in SENTENCE_MODEL_FILES:
                lines.append(f"    ({repository!r}, {filename!r}, {revision!r}),")
            lines.extend(
                [
                    "):",
                    "    hf_hub_download(repo_id=repo_id, filename=filename, "
                    "revision=revision, cache_dir=cache_dir)",
                ]
            )
            script = "\n".join(lines) + "\n"

            def progress(_process: subprocess.Popen | None = None) -> int:
                arrived = max(0, _folder_bytes(cache) - baseline)
                fraction = (
                    min(arrived / SENTENCE_MODEL_DOWNLOAD_BYTES, 1.0)
                    if SENTENCE_MODEL_DOWNLOAD_BYTES
                    else None
                )
                execution.report_progress(
                    fraction,
                    "Downloading the model that finds sentences: "
                    f"{_arrived_size(arrived, SENTENCE_MODEL_DOWNLOAD_BYTES)}",
                )
                return arrived

            self._run_download(
                execution,
                CommandSpec(
                    argv=(*command, "-c", script),
                    env=environment,
                    timeout_seconds=60 * 60,
                    label="sentence-model",
                ),
                progress,
                "the model that finds sentences",
            )
        except CancellationRequested:
            raise
        except Exception as error:
            logging.warning("Could not fetch the sentence model: %s", error)
            execution.context.event_sink.emit(
                "sentence_model.failed",
                {
                    "error": str(error)[:300],
                    "message": "Pandrator fetches it with the first narration.",
                },
                component_id="pandrator",
                operation_id=execution.operation.id,
            )
            return {
                "fetched": False,
                "error": str(error)[:500],
                "message": "Pandrator fetches it with the first narration.",
            }
        execution.report_progress(1.0, "The model that finds sentences is ready")
        return {"fetched": True}

    def _prepare_python(
        self,
        execution: OperationTaskContext,
        environment: dict[str, str],
        reached: float,
        *,
        command: tuple[str, ...] = (),
        message: str = "Downloading Pandrator's Python packages, which happens once",
    ) -> None:
        """Make Pandrator's Python before a model download that needs it.

        In a first installation Pixi downloads its packages here. That writes
        nothing into the model's folder, so on a slow line it was taken for a
        model download that stands still.
        """

        command = command or python_command(execution.context.layout)
        if len(command) == 1:
            return  # An interpreter that is there.

        shown = -1
        tracker: WrittenBytes | None = None

        def progress(process: subprocess.Popen | None = None) -> int:
            nonlocal shown, tracker
            now = time.monotonic()
            if process is not None:
                try:
                    observed = psutil.Process(process.pid)
                except (psutil.Error, OSError):
                    observed = None
                if observed is not None:
                    if tracker is None:
                        tracker = WrittenBytes(observed, now, sample_seconds=0.0)
                    tracker.sample(now, process=observed)
            total = tracker.total if tracker is not None else 0
            if total != shown:
                shown = total
                written = f" ({total / 1e6:,.0f} MB written so far)" if total > 0 else ""
                execution.report_progress(reached, message + written)
            return total

        self._run_download(
            execution,
            CommandSpec(
                argv=(*command, "-c", "pass"),
                env=environment,
                timeout_seconds=_MODEL_LIMIT_SECONDS,
                label="pandrator-python",
            ),
            progress,
            "Pandrator's Python packages",
        )

    def _execute_stage_audio_cpp(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> dict:
        """Acquire the signed runtime and stage model-manager packages."""

        execution.check_cancelled()
        definition = self._definition(execution, task)
        raw_assets = task.inputs.get("assets")
        if not isinstance(raw_assets, list) or not raw_assets:
            raise UnsupportedTask("The audio.cpp runtime asset contract is missing.")
        specifications: list[tuple[dict, str, ArtifactSpec]] = []
        try:
            for raw_asset in raw_assets:
                if not isinstance(raw_asset, dict):
                    raise ValueError("asset entry is not an object")
                filename = str(raw_asset["filename"])
                self._safe_archive_filename(filename, "audio.cpp runtime")
                specifications.append(
                    (
                        raw_asset,
                        filename,
                        ArtifactSpec(
                            url=str(raw_asset["url"]),
                            sha256=str(raw_asset["sha256"]),
                            filename=filename,
                        ),
                    )
                )
        except (KeyError, TypeError, ValueError) as error:
            raise UnsupportedTask("The audio.cpp runtime asset contract is invalid.") from error

        raw_models = task.inputs.get("models")
        if not isinstance(raw_models, list) or not raw_models:
            raise UnsupportedTask("The audio.cpp model package contract is missing.")
        try:
            packages = [model_package(str(package_id)) for package_id in raw_models]
        except ValueError as error:
            raise UnsupportedTask(str(error)) from error
        if len({package.id for package in packages}) != len(packages):
            raise UnsupportedTask("The audio.cpp model package contract contains duplicates.")
        # Components a selected model needs are installed and verified with it.
        components = list(component_packages(package.id for package in packages))
        installed = [*packages, *components]

        effective = str(task.inputs.get("effective_compute") or "cpu")
        # Model selections and repairs can change a slot without changing the
        # runtime version. Only retries of this operation may reuse its slot.
        revision = (
            f"audio-cpp-{task.inputs.get('version') or AUDIO_CPP_VERSION}-"
            f"{effective}-{execution.operation.id}"
        )

        target = self._staging_source(execution, definition.id)
        markers = self._source_markers(execution, definition)
        receipt = None
        receipt_path = target / "install.json"
        if target.is_dir() and receipt_path.is_file():
            try:
                loaded = json.loads(receipt_path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                loaded = None
            if isinstance(loaded, dict) and isinstance(loaded.get("effective_backend"), str):
                receipt = loaded
        if receipt is not None and self._markers_present(target, markers):
            effective = str(receipt.get("effective_backend") or effective)
            revision = (
                f"audio-cpp-{task.inputs.get('version') or AUDIO_CPP_VERSION}-"
                f"{effective}-{execution.operation.id}"
            )
            if (
                all(
                    package.marker_path(target / "models").is_file()
                    and all(
                        path.is_file() and _sha256_file(path) == expected_sha256
                        for path, expected_sha256 in zip(
                            package.required_paths(target / "models"),
                            package.sha256,
                            strict=True,
                        )
                    )
                    for package in installed
                )
                and espeak_ready(target, execution.context.system)
                and (
                    not task.inputs.get("kokoro_japanese")
                    or kokoro_japanese_ready(
                        target, packages, execution.context.system, execution.check_cancelled
                    )
                )
            ):
                return {
                    "staged_path": str(target),
                    "revision": revision,
                    "models": [package.id for package in packages],
                    "components": [package.id for package in components],
                    "reused": True,
                }

        staging_root = target.parent
        execution.context.layout.require_within(
            staging_root,
            roots=(execution.context.layout.staging,),
        )
        if staging_root.exists():
            # An attempt the Manager was stopped in may hold finished models.
            keep_packages(execution.context.layout, target, digest=_sha256_file)
            try:
                remove_tree(staging_root, attempts=10)
            except OSError as error:
                # Models in it can be links to files that the running engine reads.
                # It goes with the rest of the operation's folder.
                logging.info("Left an earlier attempt where it is: %s", error)
                move_path(
                    staging_root,
                    staging_root.with_name(f"{staging_root.name}-{time.time_ns()}"),
                    attempts=10,
                )
        staging_root.mkdir(parents=True, exist_ok=True)
        unpacked = staging_root / "unpacked"
        offline = bool(task.inputs.get("offline"))
        if offline:
            raise UnsupportedTask(
                "Offline audio.cpp installation is unavailable because the Manager "
                "does not yet cache model packages for offline reuse. Pandrator "
                "verifies immutable model payloads, but model installation still "
                "requires an online fetch."
            )
        # Progress counts the bytes fetched: the archives, then the models the
        # plan expects to download. Models it expects to reuse add nothing.
        labels = {
            model.id: (model.label.removesuffix(" GGUF"), model.estimated_download_bytes or 0)
            for model in definition.models
        }
        for component in components:
            labels[component.id] = (
                component.label or component.id,
                component_download_bytes(component.id),
            )
        changes = task.inputs.get("model_changes")
        fetched = (
            {
                *changes.get("add", ()),
                *(task.inputs.get("model_refreshes") or ()),
            }
            if isinstance(changes, dict)
            else {package.id for package in packages}
        )
        fetched.update(component.id for component in component_packages(fetched))
        expected = {
            package.id: labels.get(package.id, ("", 0))[1] if package.id in fetched else 0
            for package in installed
        }
        archive_sizes = [
            int(raw_asset.get("size_bytes") or _UNKNOWN_ARCHIVE_BYTES)
            for raw_asset, _filename, _specification in specifications
        ]
        system = execution.context.system
        espeak_bytes = espeak_download_bytes(system)
        japanese_bytes = (
            kokoro_japanese_download_bytes(system) if task.inputs.get("kokoro_japanese") else 0
        )
        total_bytes = sum(archive_sizes) + sum(expected.values()) + espeak_bytes + japanese_bytes
        done_bytes = 0

        selected_assets: list[str] = []
        tools_archive: str | None = None
        for number, (raw_asset, filename, specification) in enumerate(specifications, 1):
            execution.check_cancelled()
            cache_path = execution.context.layout.cache / "artifacts" / "audio_cpp" / filename
            size = archive_sizes[number - 1]

            def archive_progress(
                written: int,
                declared: int | None,
                *,
                before: int = done_bytes,
                size: int = size,
                number: int = number,
            ) -> None:
                whole = declared or size
                execution.report_progress(
                    (before + size * min(written / whole, 1.0)) / total_bytes,
                    f"Downloading the speech program, file {number} of "
                    f"{len(specifications)}: {_arrived_size(written, whole)}",
                )

            going_on_shown = False

            def resumed(
                saved: int,
                declared: int | None,
                *,
                size: int = size,
                before: int = done_bytes,
            ) -> None:
                nonlocal going_on_shown
                if going_on_shown:
                    return
                going_on_shown = True
                _going_on_progress(
                    execution,
                    saved,
                    declared or size,
                    before=before,
                    total=total_bytes,
                )

            try:
                selected = ArtifactDownloader(
                    cancellation=execution.cancellation,
                    environment=execution.context.environment,
                    on_progress=archive_progress,
                    on_resume=resumed,
                ).download(specification, cache_path, offline=offline)
            except Exception as error:
                name_download(error, "the speech program")
                raise
            done_bytes += size
            execution.report_progress(done_bytes / total_bytes, "Unpacking the speech program")
            if raw_asset.get("kind") == TOOLS_KIND:
                # Kept apart, so nothing of it can overwrite the server's files.
                tools_archive = filename
                SafeExtractor().extract(selected, staging_root / "tools-unpacked")
            else:
                SafeExtractor().extract(selected, unpacked)
            selected_assets.append(str(raw_asset.get("filename") or specification.filename))

        # Upstream runtime archives are root-normalized: the server binary,
        # model-manager script, and model_specs directory live directly below
        # the archive root. Refuse an unexpected enclosing/member root instead
        # of guessing and risking a broken or transient path in the slot.
        server_name = (
            "audiocpp_server.exe"
            if execution.context.system.casefold() == "windows"
            else "audiocpp_server"
        )
        server_source = unpacked / server_name
        manager_source = unpacked / "tools" / "model_manager_v2.py"
        if not server_source.is_file() or not manager_source.is_file():
            missing = [
                str(path.relative_to(unpacked))
                for path in (server_source, manager_source)
                if not path.is_file()
            ]
            raise RuntimeError(
                "The verified audio.cpp archive did not contain the expected "
                "archive-root files: " + ", ".join(missing) + "."
            )
        self._pin_audio_cpp_model_specs(unpacked / "model_specs", installed)
        target.mkdir(parents=True, exist_ok=True)
        for source in unpacked.iterdir():
            destination = target / source.name
            _move_or_copy(source, destination)
        staged_server = target / server_name
        if execution.context.system.casefold() != "windows":
            staged_server.chmod(staged_server.stat().st_mode | 0o755)
            staged_cli = target / "audiocpp_cli"
            if staged_cli.is_file():
                staged_cli.chmod(staged_cli.stat().st_mode | 0o755)
        if tools_archive is not None:
            _install_tools(staging_root / "tools-unpacked", target)
            shutil.rmtree(staging_root / "tools-unpacked")

        models_root = target / "models"
        invocations: list[list[str]] = []
        active_slot = active_component_path(execution.context.layout, definition.id)
        reused_models: dict[str, str] = {}
        model_installer_environment = {
            **application_pixi_environment(execution.context.layout),
            "SSL_CERT_FILE": str(select_ca_bundle(execution.context.environment).path),
        }
        python_ready = False
        for index, package in enumerate(installed, 1):
            execution.check_cancelled()
            label, bytes_expected = labels.get(package.id, (package.id, 0))
            name = label or package.id
            step = f"model {index} of {len(installed)}: {name}"
            execution.report_progress(done_bytes / total_bytes, f"Checking {step}")
            reuse_mode = None
            for source_slot, disposable in (
                (active_slot, False),
                (kept_slot(execution.context.layout, package.id), True),
            ):
                reuse_mode = reuse_verified_package(
                    source_slot,
                    models_root,
                    package,
                    _sha256_file,
                    execution.check_cancelled,
                    disposable=disposable,
                )
                if reuse_mode is not None:
                    break
            if reuse_mode is not None:
                reused_models[package.id] = reuse_mode
                self._merge_model_package_provenance(
                    package.marker_path(models_root),
                    package,
                )
                done_bytes += expected[package.id]
                continue
            drop_kept_download(execution.context.layout, package.id)
            if not expected[package.id]:
                # Meant to be reused, but its files are damaged.
                expected[package.id] = bytes_expected
                total_bytes += bytes_expected
            # The plan counted a kept download as one that needs no more room.
            free = free_bytes(target)
            if free is not None and free < bytes_expected:
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), str(target))
            if not python_ready:
                python_ready = True
                self._prepare_python(
                    execution, model_installer_environment, done_bytes / total_bytes
                )
            invocation = [
                *python_command(execution.context.layout),
                str(target / "tools" / "model_manager_v2.py"),
                "install",
                package.id,
                "--models-root",
                str(models_root),
            ]
            invocations.append(invocation)

            def model_progress(
                _process: subprocess.Popen | None = None,
                *,
                package: AudioCppModelPackage = package,
                before: int = done_bytes,
                whole: int = total_bytes,
                detail: str = f"Downloading {step} ({_approximate_size(bytes_expected)})",
            ) -> int:
                written = _package_bytes_on_disk(models_root, package)
                execution.report_progress(
                    (before + min(written, expected[package.id])) / whole, detail
                )
                return written

            def remove_partial(*, package: AudioCppModelPackage = package) -> None:
                # The installer starts every file again from nothing.
                for folder in _partial_folders(models_root, package):
                    shutil.rmtree(folder, ignore_errors=True)

            self._run_download(
                execution,
                CommandSpec(
                    argv=tuple(invocation),
                    cwd=target,
                    env=model_installer_environment,
                    timeout_seconds=_MODEL_LIMIT_SECONDS,
                    stall_seconds=_MODEL_STALL_SECONDS,
                    label=f"audio-cpp-model-{package.id}",
                ),
                model_progress,
                name,
                clean=remove_partial,
            )
            missing_outputs = [
                path for path in package.required_paths(models_root) if not path.is_file()
            ]
            if missing_outputs:
                raise RuntimeError(
                    f"audio.cpp model manager did not install every required file "
                    f"for {package.id}: "
                    + ", ".join(str(path.relative_to(models_root)) for path in missing_outputs)
                )
            done_bytes += expected[package.id]
            execution.report_progress(done_bytes / total_bytes, f"Checking {step}")
            for path, expected_sha256 in zip(
                package.required_paths(models_root), package.sha256, strict=True
            ):
                actual_sha256 = _sha256_file(path)
                if actual_sha256 != expected_sha256:
                    raise RuntimeError(
                        f"audio.cpp model package {package.id} failed SHA-256 "
                        f"verification: {path.relative_to(models_root)}."
                    )
            self._merge_model_package_provenance(
                package.marker_path(models_root),
                package,
            )

        def support_downloader(name: str, before: int, size: int) -> ArtifactDownloader:
            """Reports the files of one add-on, which come one after another."""

            finished = latest = 0

            def progress(written: int, _declared: int | None) -> None:
                nonlocal finished, latest
                if written < latest:
                    finished += latest
                latest = written
                arrived = min(finished + written, size)
                execution.report_progress(
                    (before + arrived) / total_bytes,
                    f"Downloading {name}: {_arrived_size(arrived, size)}",
                )

            return ArtifactDownloader(
                cancellation=execution.cancellation,
                environment=execution.context.environment,
                on_progress=progress,
            )

        espeak = prepare_espeak(
            target,
            system=system,
            cache_root=execution.context.layout.cache / "artifacts" / "audio_cpp",
            downloader=support_downloader("the pronunciation files", done_bytes, espeak_bytes),
            check_cancelled=execution.check_cancelled,
        )
        done_bytes += espeak_bytes
        japanese = {}
        if task.inputs.get("kokoro_japanese"):
            japanese = prepare_kokoro_japanese(
                target,
                packages,
                system=system,
                cache_root=execution.context.layout.cache / "artifacts" / "audio_cpp",
                downloader=support_downloader("Japanese support", done_bytes, japanese_bytes),
                check_cancelled=execution.check_cancelled,
            )
        requested_backend = str(task.inputs.get("requested_compute") or "auto")
        device_changed_from: str | None = None
        devices = list_devices(
            target / server_name,
            target,
            execution.context.environment,
        )
        if devices is not None and not backend_has_device(devices, effective):
            if requested_backend != "auto":
                raise RuntimeError(
                    f"audio.cpp cannot use {effective.upper()}: no "
                    f"{effective.upper()} device was found. Choose CPU, or install "
                    "the graphics driver, then try again."
                )
            if effective != "cpu":
                device_changed_from = effective
                effective = "cpu"
                revision = (
                    f"audio-cpp-{task.inputs.get('version') or AUDIO_CPP_VERSION}-"
                    f"{effective}-{execution.operation.id}"
                )
        config = server_config(
            effective,
            [package.id for package in packages],
            drama3_memory=task.inputs.get("drama3_memory", "native"),
        )
        for entry in config["models"]:
            prepared = japanese.get("models", {}).get(entry["id"])
            if prepared:
                entry["path"] = prepared["path"]
            if options := espeak_session_options(entry["family"], execution.context.system):
                entry["session_options"] = {**options, **entry.get("session_options", {})}
        own_options = written_options(config["models"])
        own_settings = written_settings(config)
        if active_slot is not None:
            keep_user_settings(config, active_slot, execution.context.system)
            keep_unreadable_settings(active_slot, target)
        _atomic_json(target / "server.json", config)
        execution.report_progress(1.0, "Finishing the installation")
        _atomic_json(
            target / "install.json",
            {
                "component": definition.id,
                "version": str(task.inputs.get("version") or AUDIO_CPP_VERSION),
                "requested_backend": requested_backend,
                "effective_backend": effective,
                "device_changed_from": device_changed_from,
                "assets": selected_assets,
                "tools": (
                    {"archive": tools_archive, "directory": TOOLS_DIRECTORY}
                    if tools_archive
                    else None
                ),
                # What the Manager wrote, so a later version can tell its own
                # settings from ones the user changed (B7).
                "server_options": own_options,
                "server_settings": own_settings,
                "models": [package.id for package in packages],
                "components": [package.id for package in components],
                "model_revisions": {package.id: package.revision for package in installed},
                "model_repositories": {package.id: package.repository for package in installed},
                # Retain the historical summary field for older readers;
                # model_revisions is authoritative when packages have mixed pins.
                "model_revision": AUDIO_CPP_MODEL_REVISION,
                "model_digest_verification": "sha256",
                "model_reuse": reused_models,
                "espeak_ng": espeak,
                "kokoro_japanese": japanese,
            },
        )
        shutil.rmtree(unpacked)
        execution.check_cancelled()
        return {
            "staged_path": str(target),
            "revision": revision,
            "models": [package.id for package in packages],
            "components": [package.id for package in components],
            "assets": selected_assets,
            "model_manager": invocations,
            "reused_models": reused_models,
            "reused": False,
            "effective_compute": effective,
            "device_changed_from": device_changed_from,
        }
