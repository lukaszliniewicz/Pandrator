"""Installing "Text recognition": its files, its models and its own Python."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import psutil

from ..artifacts.download import ArtifactDownloader
from ..components.text_recognition import (
    MANIFEST_NAME,
    PROTOCOL,
    RECEIPT_NAME,
    WORKER_NAME,
    component_files,
    component_revision,
    environment_python,
    model_artifacts,
    model_bytes,
    package_sizes,
)
from ..control_files import atomic_json
from ..environments import pixi_executable
from ..failures import ServiceFailure, name_download
from ..models import TaskSpec
from ..processes.runner import CommandRunner, CommandSpec
from ..processes.written_bytes import WrittenBytes
from ..runtime_specs import pixi_environment
from ..sizes import _arrived_size
from ..tls import select_ca_bundle
from .contracts import OperationTaskContext
from .staging_tasks import ComponentStagingTasks

_PACKAGES_LIMIT_SECONDS = 24 * 60 * 60
# Nothing written for this long, and the download of the packages has died.
_PACKAGES_STALL_SECONDS = 10 * 60
_CHECK_LIMIT_SECONDS = 10 * 60


def _link_or_copy(source: Path, destination: Path) -> None:
    """The same file under a second name, so that it takes its room only once."""

    try:
        os.link(source, destination)
    except OSError:
        shutil.copy2(source, destination)


class TextRecognitionTasks(ComponentStagingTasks):
    """The one task of "Text recognition" that differs from other components."""

    def _execute_stage_text_recognition(
        self, execution: OperationTaskContext, task: TaskSpec
    ) -> dict:
        execution.check_cancelled()
        definition = self._definition(execution, task)
        layout = execution.context.layout
        revision = component_revision()
        target = self._staging_source(execution, definition.id)
        # Written last, so a folder that has it is whole.
        if (target / RECEIPT_NAME).is_file():
            return {"staged_path": str(target), "revision": revision, "reused": True}
        if target.parent.exists():
            shutil.rmtree(layout.require_within(target.parent, roots=(layout.staging,)))
        target.mkdir(parents=True)
        for name, content in component_files().items():
            (target / name).write_bytes(content)
        packages = package_sizes(execution.context.system).download_bytes
        whole = model_bytes() + packages
        self._fetch_models(execution, target / "models", whole)
        self._install_packages(execution, target, model_bytes() / whole, packages / whole)
        execution.report_progress(1.0, "Reading a first line of text")
        text = self._read_a_line(execution, target)
        atomic_json(
            target / RECEIPT_NAME,
            {
                "component": definition.id,
                "revision": revision,
                "protocol": PROTOCOL,
                "python": environment_python(execution.context.system),
                "worker": WORKER_NAME,
                "models": {item.filename: item.sha256 for item in model_artifacts()},
                "check": text,
            },
        )
        execution.check_cancelled()
        return {"staged_path": str(target), "revision": revision, "reused": False}

    @staticmethod
    def _fetch_models(execution: OperationTaskContext, folder: Path, whole: int) -> None:
        folder.mkdir()
        cache = execution.context.layout.cache / "artifacts" / "text_recognition"
        done = 0
        for artifact in model_artifacts():
            execution.check_cancelled()

            def progress(written: int, _declared: int | None, *, before: int = done) -> None:
                execution.report_progress(
                    (before + written) / whole,
                    f"Downloading the models that read text: "
                    f"{_arrived_size(before + written, model_bytes())}",
                )

            name = str(artifact.filename)
            try:
                fetched = ArtifactDownloader(
                    cancellation=execution.cancellation,
                    environment=execution.context.environment,
                    on_progress=progress,
                ).download(artifact, cache / name)
            except Exception as error:
                name_download(error, "the models that read text")
                raise
            _link_or_copy(fetched, folder / name)
            done += int(artifact.size_bytes or 0)

    def _install_packages(
        self, execution: OperationTaskContext, target: Path, reached: float, share: float
    ) -> None:
        layout = execution.context.layout
        expected = package_sizes(execution.context.system)
        # Pixi writes what it downloads, and then what it unpacks.
        expected_writes = expected.download_bytes + expected.installed_bytes
        tracker: WrittenBytes | None = None

        def progress(process: subprocess.Popen | None = None) -> int:
            nonlocal tracker
            now = time.monotonic()
            if process is not None:
                try:
                    observed = psutil.Process(process.pid)
                except psutil.Error:
                    observed = None
                if observed is not None:
                    if tracker is None:
                        tracker = WrittenBytes(observed, now, sample_seconds=0.0)
                    tracker.sample(now, process=observed)
            written = tracker.total if tracker is not None else 0
            detail = "Installing the packages that read text"
            if written:
                detail += f": {written / 1e6:,.0f} MB written so far"
            execution.report_progress(reached + share * min(written / expected_writes, 1.0), detail)
            return written

        self._run_download(
            execution,
            CommandSpec(
                argv=(
                    str(pixi_executable(layout, target / MANIFEST_NAME)),
                    "install",
                    "--manifest-path",
                    str(target / MANIFEST_NAME),
                    "--locked",
                ),
                cwd=target,
                env={
                    **pixi_environment(layout),
                    "SSL_CERT_FILE": str(select_ca_bundle(execution.context.environment).path),
                },
                timeout_seconds=_PACKAGES_LIMIT_SECONDS,
                stall_seconds=_PACKAGES_STALL_SECONDS,
                label="text-recognition-packages",
            ),
            progress,
            "the packages that read text",
        )

    @staticmethod
    def _read_a_line(execution: OperationTaskContext, target: Path) -> str:
        """Start the program once on this computer; it loads every model and reads a line."""

        runner = CommandRunner(
            cancellation=execution.cancellation,
            base_environment=execution.context.environment,
        )
        try:
            result = runner.run(
                CommandSpec(
                    argv=(
                        str(target / environment_python(execution.context.system)),
                        *("-E", "-s", "-X", "utf8"),
                        str(target / WORKER_NAME),
                        "--check",
                    ),
                    cwd=target,
                    timeout_seconds=_CHECK_LIMIT_SECONDS,
                    label="text-recognition-check",
                )
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            raise ServiceFailure(
                "Text recognition was downloaded, but it could not read a test line on this "
                "computer, so it was not installed. The log of the Manager says more."
            ) from error
        return str(json.loads(result.stdout.strip().splitlines()[-1])["text"])
