"""Built-in typed task handlers for staged component slots and ownership."""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path

from ..artifacts import ArtifactDownloader
from ..components.kept_downloads import keep_packages
from ..components.kept_downloads import tidy as tidy_kept_downloads
from ..components.slots import component_container
from ..control_files import remove_tree
from ..environments import PIXI_VERSION, PixiBootstrapper, pixi_asset_for
from ..errors import ManagerError
from ..legacy_data import (
    legacy_data_inventory,
    legacy_item_copied,
)
from ..models import TaskSpec
from ..preflight import HostPreflight
from ..processes import CommandRunner
from ..sizes import _arrived_size
from .activation_tasks import ComponentActivationTasks
from .contracts import OperationTaskContext, UnsupportedTask
from .recognition_tasks import TextRecognitionTasks
from .release_tasks import ReleaseTasks
from .service_tasks import ServiceTasks
from .staging_tasks import _going_on_progress
from .task_files import _sha256_file
from .tidy import remove, set_aside
from .uninstall_tasks import UninstallTasks


class FilesystemTaskHandler(
    ReleaseTasks, UninstallTasks, TextRecognitionTasks, ComponentActivationTasks, ServiceTasks
):
    """Executes only manager-generated task kinds; no raw API command exists."""

    supported_kinds = frozenset(
        {
            "stage_component",
            "stage_crispasr",
            "stage_audio_cpp",
            "stage_text_recognition",
            "verify_component",
            "activate_component",
            "validate_service",
            "speech_check",
            "stop_service",
            "remove_owned_component",
            "preflight_operation",
            "ensure_runtime_tool",
            "download_sentence_model",
            "verify_release",
            "download_release",
            "stage_release",
            "reconcile_legacy_data",
            "prepare_manager_handoff",
            "start_application",
            "stop_all_services",
            "export_uninstall_data",
            "prepare_uninstall_handoff",
        }
    )

    def execute(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> dict:
        if task.kind not in self.supported_kinds:
            raise UnsupportedTask(f"Unsupported operation task kind: {task.kind}")
        return getattr(self, f"_execute_{task.kind}")(execution, task)

    def rollback(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
        result: dict,
    ) -> None:
        method = getattr(self, f"_rollback_{task.kind}", None)
        if method is not None:
            method(execution, task, result)

    def _execute_preflight_operation(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> dict:
        del task
        checks = HostPreflight(
            execution.context,
            execution.registry,
        ).evaluate(
            desired=execution.plan.desired,
            tasks=execution.plan.tasks,
            additional_disk_bytes=sum(
                int(item.get("bytes") or 0)
                for item in execution.plan.additional_downloads
                if isinstance(item, dict)
            ),
        )
        HostPreflight.require_success(checks)
        return {"checks": [check.model_dump(mode="json") for check in checks]}

    def _execute_ensure_runtime_tool(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> dict:
        tool = str(task.inputs.get("tool") or "")
        version = str(task.inputs.get("version") or "")
        if tool != "pixi" or version != PIXI_VERSION:
            raise UnsupportedTask(f"Unsupported runtime tool requirement: {tool} {version}")
        asset = pixi_asset_for(
            execution.context.system,
            execution.context.architecture,
        )

        def download_progress(written: int, declared: int | None) -> None:
            whole = declared or asset.size_bytes
            fraction = min(written / whole, 1.0) if whole else None
            execution.report_progress(
                fraction,
                f"Downloading Pixi: {_arrived_size(written, whole)}",
            )

        going_on_shown = False

        def resumed(saved: int, declared: int | None) -> None:
            nonlocal going_on_shown
            if going_on_shown:
                return
            going_on_shown = True
            _going_on_progress(execution, saved, declared or asset.size_bytes)

        bootstrapper = PixiBootstrapper(
            execution.context,
            runner=CommandRunner(
                cancellation=execution.cancellation,
                base_environment=execution.context.environment,
            ),
            downloader=ArtifactDownloader(
                cancellation=execution.cancellation,
                environment=execution.context.environment,
                on_progress=download_progress,
                on_resume=resumed,
            ),
            asset=asset,
        )
        target = bootstrapper.target.resolve(strict=False)
        manager_owned = any(
            record["owner_kind"] == "runtime_tool"
            and record["owner_id"] == "pixi"
            and Path(record["path"]).resolve(strict=False) == target
            for record in execution.store.owned_paths()
        )
        return bootstrapper.ensure(
            execution.context.layout.staging / execution.operation.id,
            execution.context.layout.backups / execution.operation.id,
            replace_existing=manager_owned,
            offline=any(
                bool(state.options.get("offline")) for state in execution.plan.desired.values()
            ),
        )

    def _rollback_ensure_runtime_tool(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
        result: dict,
    ) -> None:
        del result
        if str(task.inputs.get("tool") or "") != "pixi":
            return
        PixiBootstrapper(execution.context).rollback(
            execution.context.layout.staging / execution.operation.id
        )

    def _execute_remove_owned_component(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> dict:
        definition = self._definition(execution, task)
        ownership_records = [
            record
            for record in execution.store.owned_paths()
            if record["owner_id"] == definition.id
            and record["owner_kind"] in {"component", "legacy_component"}
        ]
        owned = [Path(record["path"]) for record in ownership_records]
        container = component_container(execution.context.layout, definition.id)
        if container.exists() and container not in owned:
            owned.append(container)
        if not owned:
            raise RuntimeError(
                f"Refusing to remove {definition.label}: no positive ownership "
                "manifest is available. Import or repair the legacy installation first."
            )
        legacy_roots = [
            Path(record["path"]).expanduser().resolve(strict=False)
            for record in ownership_records
            if record["owner_kind"] == "legacy_component"
        ]
        # Data the manager has already copied to data/ can go with the source.
        embedded_data = [
            str(item.source)
            for item in legacy_data_inventory(execution.context.layout).items
            if any(
                item.source.resolve(strict=False) == root
                or execution.context.layout.contains(root, item.source)
                for root in legacy_roots
            )
            and not legacy_item_copied(execution.context.layout, item)
        ]
        if embedded_data:
            raise ManagerError(
                "legacy_data_reconciliation_required",
                "This legacy component still contains mutable data. Use a "
                "reviewed application migration or whole-product uninstall "
                "so the manager can preserve it before removing the source.",
                {
                    "component_id": definition.id,
                    "paths": embedded_data,
                },
                409,
            )
        # A component-container ownership record supersedes any child records.
        # Moving both would make execution order-dependent and break rollback.
        canonical_owned = sorted(
            {path.expanduser().resolve(strict=False) for path in owned},
            key=lambda path: (len(path.parts), str(path).casefold()),
        )
        owned = [
            candidate
            for index, candidate in enumerate(canonical_owned)
            if not any(
                execution.context.layout.contains(parent, candidate) and parent != candidate
                for parent in canonical_owned[:index]
            )
        ]
        backup_root = execution.context.layout.backups / execution.operation.id / definition.id
        moved: list[dict[str, str]] = []
        for index, source in enumerate(owned):
            destination = backup_root / f"{index}-{source.name}"
            execution.context.layout.require_within(
                destination,
                roots=(execution.context.layout.backups,),
            )
            if destination.exists():
                if source.exists():
                    raise RuntimeError(
                        f"Both the owned path and its operation backup exist: {source}"
                    )
                moved.append({"source": str(source), "backup": str(destination)})
                continue
            if not source.exists():
                continue
            execution.context.layout.require_within(
                source,
                roots=(execution.context.layout.root,),
            )
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.replace(source, destination)
            moved.append({"source": str(source), "backup": str(destination)})
        return {"moved": moved, "backup_root": str(backup_root)}

    def _rollback_remove_owned_component(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
        result: dict,
    ) -> None:
        definition = self._definition(execution, task)
        moved = list(result.get("moved") or [])
        if not moved:
            owned = [
                Path(record["path"]).expanduser().resolve(strict=False)
                for record in execution.store.owned_paths()
                if record["owner_id"] == definition.id
                and record["owner_kind"] in {"component", "legacy_component"}
            ]
            container = component_container(
                execution.context.layout,
                definition.id,
            )
            if container not in owned:
                owned.append(container)
            canonical_owned = sorted(
                set(owned),
                key=lambda path: (len(path.parts), str(path).casefold()),
            )
            owned = [
                candidate
                for index, candidate in enumerate(canonical_owned)
                if not any(
                    execution.context.layout.contains(parent, candidate) and parent != candidate
                    for parent in canonical_owned[:index]
                )
            ]
            backup_root = execution.context.layout.backups / execution.operation.id / definition.id
            moved = [
                {
                    "source": str(source),
                    "backup": str(backup_root / f"{index}-{source.name}"),
                }
                for index, source in enumerate(owned)
                if (backup_root / f"{index}-{source.name}").exists()
            ]
        for record in reversed(moved):
            source = Path(record["source"])
            backup = Path(record["backup"])
            if not backup.exists():
                continue
            execution.context.layout.require_within(
                backup,
                roots=(execution.context.layout.backups,),
            )
            execution.context.layout.require_within(
                source,
                roots=(execution.context.layout.root,),
            )
            source.parent.mkdir(parents=True, exist_ok=True)
            os.replace(backup, source)

    def finalize(
        self,
        execution: OperationTaskContext,
        *,
        succeeded: bool,
    ) -> None:
        if not succeeded:
            # Task rollback restores launch contracts before pointer rollback.
            # Restore their running intent only after every rollback succeeds.
            self._restore_application_after_rollback(execution)
        # What is still here was not put into use: the installation stopped, or a
        # first one went on without audio.cpp. Its finished models are good.
        keep_packages(
            execution.context.layout,
            self._staging_source(execution, "audio_cpp"),
            digest=_sha256_file,
        )
        tidy_kept_downloads(execution.context.layout, installed=succeeded)
        operation_staging = execution.context.layout.staging / execution.operation.id
        if operation_staging.exists():
            execution.context.layout.require_within(
                operation_staging,
                roots=(execution.context.layout.staging,),
            )
            try:
                remove_tree(operation_staging, attempts=10)
            except OSError as error:
                # Models in it can be links to files that the running engine reads.
                # What is left goes with the next operation or the next start.
                logging.warning("Could not remove %s yet: %s", operation_staging, error)
        if succeeded:
            backup = execution.context.layout.backups / execution.operation.id
            if backup.exists():
                execution.context.layout.require_within(
                    backup,
                    roots=(execution.context.layout.backups,),
                )
                shutil.rmtree(backup)
            remove(execution.context.layout, set_aside(execution.context.layout, execution.store))
