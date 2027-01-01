"""Component slot verification, activation, and rollback tasks."""

from __future__ import annotations

import json
import os
import shutil
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path

from ..components.kept_downloads import keep_packages
from ..components.runtime_bootstrap import generated_runtime_files
from ..components.slots import active_component_path, component_container, component_pointer
from ..control_files import atomic_json as _atomic_json
from ..control_files import move_path, remove_tree
from ..models import ComponentDefinition, OperationKind, TaskSpec
from ..runtime_specs import application_pixi_environment, pixi_python
from .contracts import OperationTaskContext
from .service_tasks import keep_launch_contracts
from .staging_tasks import ComponentStagingTasks
from .task_files import _sha256_file


@dataclass(frozen=True, slots=True)
class _PlannedSlot:
    destination: Path
    revision: str
    created: bool
    previous_pointer: object


class ComponentActivationTasks(ComponentStagingTasks):
    """Stateless tasks for owned component slots and activation journals."""

    def _execute_verify_component(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> dict:
        definition = self._definition(execution, task)
        stage = self._stage_result(execution, definition.id)
        root = Path(stage["staged_path"]).resolve(strict=False)
        execution.context.layout.require_within(
            root,
            roots=(execution.context.layout.staging,),
        )
        prepare = bool(task.inputs.get("prepare_environment"))
        if prepare and not root.exists():
            # An attempt that was cut off has moved it to its place already.
            root = self._planned_slot(execution, definition, stage).destination
        source_markers = self._source_markers(execution, definition)
        missing = [marker for marker in source_markers if not (root / marker).exists()]
        if missing:
            raise RuntimeError(
                f"{definition.label} staging is incomplete; missing " + ", ".join(missing)
            )
        return {
            "verified_path": str(root),
            "markers": list(source_markers),
            "revision": stage["revision"],
            **(self._prepare_environment(execution, definition, stage) if prepare else {}),
        }

    def _planned_slot(
        self,
        execution: OperationTaskContext,
        definition: ComponentDefinition,
        stage: dict,
    ) -> _PlannedSlot:
        """Where the staged version goes, decided once and read from then on."""

        staged = Path(stage["staged_path"]).resolve(strict=False)
        layout = execution.context.layout
        layout.require_within(
            staged,
            roots=(layout.staging,),
        )
        revision = str(stage["revision"] or execution.operation.id)
        safe_revision = (
            "".join(
                character for character in revision if character.isalnum() or character in "._-"
            )[:80]
            or execution.operation.id
        )
        safe_operation = "".join(
            character for character in execution.operation.id if character.isalnum()
        )
        # No longer than the name of a commit: Windows limits a path to 260
        # characters, and an environment has long ones.
        own_slot_name = f"{safe_revision[:24]}-{safe_operation[:12] or 'operation'}"
        container = component_container(layout, definition.id)
        versions = container / "versions"
        base_destination = versions / safe_revision
        # Anchor both roots before trusting containment relative to versions.
        layout.require_within(
            container,
            roots=(layout.root,),
        )
        layout.require_within(versions, roots=(container,))
        versions.mkdir(parents=True, exist_ok=True)
        pointer = component_pointer(layout, definition.id)
        activation_journal = staged.parent / "activation.json"
        layout.require_within(
            activation_journal,
            roots=(layout.staging,),
        )
        source_markers = self._source_markers(execution, definition)
        destination = base_destination
        if activation_journal.is_file():
            try:
                journal = json.loads(activation_journal.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
                raise RuntimeError(f"{definition.label} activation journal is invalid.") from error
            if (
                not isinstance(journal, dict)
                or journal.get("component_id") != definition.id
                or not isinstance(journal.get("destination"), str)
            ):
                raise RuntimeError(
                    f"{definition.label} activation journal does not match the planned slot."
                )
            journal_destination = layout.require_within(
                Path(journal["destination"]),
                roots=(versions,),
            )
            if journal_destination.name not in {safe_revision, own_slot_name}:
                raise RuntimeError(
                    f"{definition.label} activation journal does not match the planned slot."
                )
            destination = journal_destination
            previous_pointer = journal.get("previous_pointer")
            created_slot = bool(journal.get("created_slot"))
        else:
            try:
                previous_pointer = json.loads(pointer.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                previous_pointer = None
            pointer_slot: Path | None = None
            pointer_version = None
            if isinstance(previous_pointer, dict):
                pointer_version = previous_pointer.get("version")
                raw_pointer_path = previous_pointer.get("path")
                if isinstance(raw_pointer_path, str) and raw_pointer_path:
                    try:
                        candidate = layout.require_within(
                            Path(raw_pointer_path),
                            roots=(versions,),
                        )
                    except Exception:
                        candidate = None
                    if candidate is not None and candidate.is_dir():
                        pointer_slot = candidate
            current_slot = (
                pointer_slot
                if (
                    pointer_slot is not None
                    and pointer_version == safe_revision
                    and self._markers_present(pointer_slot, source_markers)
                )
                else None
            )
            replaced_slot = (
                base_destination.is_dir()
                and pointer_slot is not None
                and pointer_slot != base_destination
                and pointer_version == safe_revision
            )
            needs_own_slot = (
                getattr(execution.operation, "kind", None) == OperationKind.REPAIR
                or (
                    base_destination.is_dir()
                    and not self._markers_present(base_destination, source_markers)
                )
                or replaced_slot
            )
            if (
                current_slot is not None
                and getattr(execution.operation, "kind", None) != OperationKind.REPAIR
            ):
                destination = current_slot
            elif needs_own_slot:
                destination = versions / own_slot_name
            layout.require_within(
                destination,
                roots=(versions,),
            )
            created_slot = not destination.is_dir()
            _atomic_json(
                activation_journal,
                {
                    "component_id": definition.id,
                    "destination": str(destination),
                    "created_slot": created_slot,
                    "previous_pointer": previous_pointer,
                },
            )
        return _PlannedSlot(
            destination=destination,
            revision=safe_revision,
            created=created_slot,
            previous_pointer=previous_pointer,
        )

    def _prepare_environment(
        self,
        execution: OperationTaskContext,
        definition: ComponentDefinition,
        stage: dict,
    ) -> dict:
        """Make the environment of a new version in the folder where it will run.

        An environment cannot be moved, so its source goes there first. Nothing
        points to that folder yet, and the version in use goes on working.
        """

        layout = execution.context.layout
        slot = self._planned_slot(execution, definition, stage)
        destination = slot.destination
        if active_component_path(layout, definition.id) == destination.resolve(strict=False):
            return {"environment": "in use"}
        if not destination.exists():
            # Windows can hold a folder for a moment after it was written.
            move_path(Path(stage["staged_path"]).resolve(strict=False), destination)
        command = pixi_python(layout, destination)
        if not (destination / "pixi.toml").is_file() or not Path(command[0]).is_file():
            return {"environment": "made at the first start"}
        self._prepare_python(
            execution,
            application_pixi_environment(layout),
            0.0,
            command=command,
            message=f"Downloading the Python packages of the new {definition.label}",
        )
        return {"environment": "made"}

    def _rollback_verify_component(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
        result: dict,
    ) -> None:
        """Take away the new version that was prepared and never put into use."""

        del result
        if not task.inputs.get("prepare_environment"):
            return
        definition = self._definition(execution, task)
        slot = self._journalled_slot(execution, definition)
        if slot is None or not slot["created_slot"]:
            return
        layout = execution.context.layout
        path = Path(slot["active_path"]).resolve(strict=False)
        # A version that is in use is the business of the task that activates it.
        if path.exists() and active_component_path(layout, definition.id) != path:
            layout.require_within(
                path, roots=(component_container(layout, definition.id) / "versions",)
            )
            remove_tree(path)

    def _execute_activate_component(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> dict:
        execution.check_cancelled()
        definition = self._definition(execution, task)
        stage = self._stage_result(execution, definition.id)
        staged = Path(stage["staged_path"]).resolve(strict=False)
        layout = execution.context.layout
        keep_launch_contracts(execution, definition.id)
        slot = self._planned_slot(execution, definition, stage)
        source_markers = self._source_markers(execution, definition)
        destination = slot.destination
        container = component_container(layout, definition.id)
        pointer = component_pointer(layout, definition.id)
        if destination.is_dir():
            if not self._markers_present(
                destination,
                source_markers,
            ):
                raise RuntimeError(
                    f"Existing {definition.label} slot {destination.name} is incomplete."
                )
            if staged.exists():
                # The program is the same; what starts it can be newer.
                for relative in generated_runtime_files(definition.id):
                    source, target = staged / relative, destination / relative
                    # An attempt that was cut off may have moved it already.
                    if source.exists() or not target.exists():
                        os.replace(source, target)
                shutil.rmtree(staged)
        else:
            # Windows can hold a folder for a moment after its program was tried.
            move_path(staged, destination)
        pointer_payload = {
            "component_id": definition.id,
            "version": slot.revision,
            "path": str(destination),
            "activated_by": execution.operation.id,
        }
        _atomic_json(pointer, pointer_payload)
        ownership = {
            "path": str(container),
            "owner_kind": "component",
            "owner_id": definition.id,
            "evidence": {
                "operation_id": execution.operation.id,
                "revision": slot.revision,
                "markers": list(source_markers),
            },
        }
        return {
            "pointer": str(pointer),
            "active_path": str(destination),
            "revision": slot.revision,
            "created_slot": slot.created,
            "previous_pointer": slot.previous_pointer,
            "ownership": ownership,
        }

    def _journalled_slot(
        self, execution: OperationTaskContext, definition: ComponentDefinition
    ) -> dict | None:
        """What the journal of an activation says, for a task that did not finish."""

        layout = execution.context.layout
        journal_path = layout.staging / execution.operation.id / definition.id / "activation.json"
        layout.require_within(journal_path, roots=(layout.staging,))
        if not journal_path.is_file():
            return None
        try:
            journal = json.loads(journal_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
            raise RuntimeError(
                f"{definition.label} activation rollback journal is invalid."
            ) from error
        if (
            not isinstance(journal, dict)
            or journal.get("component_id") != definition.id
            or not isinstance(journal.get("destination"), str)
        ):
            raise RuntimeError(f"{definition.label} activation rollback journal is invalid.")
        return {
            "active_path": journal["destination"],
            "created_slot": bool(journal.get("created_slot")),
            "previous_pointer": journal.get("previous_pointer"),
        }

    def _rollback_activate_component(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
        result: dict,
    ) -> None:
        definition = self._definition(execution, task)
        if not result:
            journalled = self._journalled_slot(execution, definition)
            if journalled is None:
                return
            result = journalled
        removal_guard = nullcontext()
        if execution.supervisor is not None:
            removal_guard = execution.supervisor.component_slot_removal_guard(definition.id)
        elif any(
            service.component_id == definition.id and service.process is not None
            for service in execution.store.list_services()
        ):
            raise RuntimeError(
                f"Cannot roll back {definition.label} activation without a process supervisor "
                "while a managed process is recorded."
            )
        with removal_guard:
            container = component_container(execution.context.layout, definition.id)
            # Refuse redirected roots before restoring pointers or deleting slots.
            execution.context.layout.require_within(
                container,
                roots=(execution.context.layout.root,),
            )
            execution.context.layout.require_within(
                container / "versions",
                roots=(container,),
            )
            pointer = component_pointer(execution.context.layout, definition.id)
            previous = result.get("previous_pointer")
            if isinstance(previous, dict):
                _atomic_json(pointer, previous)
            else:
                try:
                    pointer.unlink()
                except FileNotFoundError:
                    pass
            if result.get("created_slot"):
                active = Path(str(result.get("active_path") or ""))
                if active.exists():
                    execution.context.layout.require_within(
                        active,
                        roots=(container / "versions",),
                    )
                    if definition.id == "audio_cpp":
                        # A later step failed; the models it downloaded are good.
                        keep_packages(execution.context.layout, active, digest=_sha256_file)
                    shutil.rmtree(active)
