"""Pure component inspection and immutable operation planning."""

from __future__ import annotations

import copy
import difflib
import hashlib
import json
import re
import uuid
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from .application_work import stop_warning
from .audio_cpp_inventory import still_offered
from .audio_cpp_packages import unknown_models_message
from .components import ComponentRegistry
from .components.audiocpp import SUPPORTED_MODEL_IDS
from .components.builtin import (
    SENTENCE_MODEL_DOWNLOAD_BYTES,
    SENTENCE_MODEL_LABEL,
    SENTENCE_MODEL_TASK_LABEL,
    sentence_model_cached,
)
from .context import ManagerContext
from .environments import PIXI_VERSION, pixi_asset_for
from .errors import ManagerError, RevisionConflict
from .models import (
    PREPARING_KINDS,
    ComponentDefinition,
    ComponentInspection,
    ComponentState,
    ConfirmationRequirement,
    DesiredComponentState,
    OperationKind,
    OperationPlan,
    TaskSpec,
)
from .preflight import HostPreflight
from .sizes import _approximate_size, unpacked_archive_bytes

# What may put an environment of Pixi into place. Its component says whether it does.
_PIXI_STAGES = frozenset({"stage_component", "stage_text_recognition"})


class PlannerValidationError(ValueError):
    """Expected request or selection errors raised while preparing a plan."""

    def __init__(self, message: str) -> None:
        bounded_message = " ".join(str(message).split())[:2_000]
        super().__init__(bounded_message or "The requested plan is invalid.")


def _preparations_first(tasks: tuple[TaskSpec, ...]) -> tuple[TaskSpec, ...]:
    """Download everything, then stop what has to stop, then change it.

    What one component needs of another it then needs for its change only.
    """

    owners = {task.id: task.component_id for task in tasks}
    needed: dict[str | None, list[str]] = {}
    prepared: list[TaskSpec] = []
    stops: list[TaskSpec] = []
    changes: list[TaskSpec] = []
    for task in tasks:
        if task.kind in PREPARING_KINDS or task.kind == "stop_service":
            own = tuple(item for item in task.dependencies if owners[item] == task.component_id)
            needed.setdefault(task.component_id, []).extend(
                item for item in task.dependencies if item not in own
            )
            selected = stops if task.kind == "stop_service" else prepared
            selected.append(task.model_copy(update={"dependencies": own}))
        else:
            dependencies = (*task.dependencies, *needed.pop(task.component_id, ()))
            changes.append(
                task.model_copy(update={"dependencies": tuple(dict.fromkeys(dependencies))})
            )
    return (*prepared, *stops, *changes)


def _model_refresh_confirmations(
    definition: ComponentDefinition,
    tasks: tuple[TaskSpec, ...],
) -> list[ConfirmationRequirement]:
    """Ask before downloading retained models not verified against the pins."""

    labels = {model.id: model.label for model in definition.models}
    sizes = {model.id: int(model.estimated_download_bytes or 0) for model in definition.models}
    requirements: list[ConfirmationRequirement] = []
    for task in tasks:
        refreshes = task.inputs.get("model_refreshes")
        if not isinstance(refreshes, list) or not refreshes:
            continue
        count = len(refreshes)
        names = ", ".join(labels.get(str(model_id), str(model_id)) for model_id in refreshes)
        size = _approximate_size(sum(sizes.get(str(model_id), 0) for model_id in refreshes))
        requirements.append(
            ConfirmationRequirement(
                kind="download",
                key=f"refresh-models:{definition.id}",
                message=(
                    f"Download again {count} installed {definition.label} "
                    f"model{'s' if count != 1 else ''} whose files differ from, "
                    f"or cannot be checked against, the versions this Manager "
                    f"pins (about {size}): {names}."
                ),
            )
        )
    return requirements


class Planner:
    def __init__(
        self,
        context: ManagerContext,
        registry: ComponentRegistry,
        *,
        plan_ttl_seconds: int = 15 * 60,
    ) -> None:
        self.context = context
        self.registry = registry
        self.preflight = HostPreflight(context, registry)
        self.plan_ttl_seconds = max(60, int(plan_ttl_seconds))
        # What Pandrator is working on; the Manager's service knows how to ask it.
        self.running_work: Callable[[], list[dict[str, Any]]] = list

    def inspect(
        self,
        component_id: str,
        desired: DesiredComponentState | None = None,
    ) -> ComponentInspection:
        definition = self.registry.definition(component_id)
        return self.registry.driver(component_id).inspect(
            self.context,
            definition,
            desired,
        )

    def normalize_desired(
        self,
        desired: dict[str, DesiredComponentState],
    ) -> dict[str, DesiredComponentState]:
        normalized = dict(desired)
        for component_id in normalized:
            try:
                self.registry.definition(component_id)
            except KeyError:
                raise PlannerValidationError(self._unknown_component(component_id)) from None
        requested_present = [
            component_id for component_id, state in normalized.items() if state.present
        ]
        for component_id in self.registry.resolve_dependencies(requested_present):
            normalized.setdefault(component_id, DesiredComponentState())
        return normalized

    def _unknown_component(self, name: str) -> str:
        """Say what was probably meant: a model's name, or a misspelt component."""

        message = f"Unknown component: {name}."
        known = [definition.id for definition in self.registry.definitions()]
        close = difflib.get_close_matches(name.casefold(), known, n=1, cutoff=0.75)
        if close:
            return f"{message} Did you mean {close[0]}?"

        def plain(value: str) -> str:
            return re.sub(r"[^a-z0-9]", "", value.casefold())

        wanted = plain(name)
        if len(wanted) >= 3 and "audio_cpp" in known:
            for model in self.registry.definition("audio_cpp").models:
                if plain(model.id).startswith(wanted):
                    label = model.label.removesuffix(" GGUF")
                    return (
                        f"{message} {label} is a model of audio_cpp: use "
                        f"--component audio_cpp --model {model.id}."
                    )
        close = difflib.get_close_matches(name.casefold(), known, n=1)
        return f"{message} Did you mean {close[0]}?" if close else message

    @staticmethod
    def _validated_model_ids(
        value: object,
        *,
        option: str,
        supported: set[str],
    ) -> list[str]:
        if not isinstance(value, list) or not value:
            raise PlannerValidationError(
                f"audio.cpp option '{option}' must be a nonempty list of model IDs."
            )
        invalid_format = [
            item
            for item in value
            if not isinstance(item, str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,119}", item) is None
        ]
        if invalid_format:
            raise PlannerValidationError(
                f"audio.cpp model package IDs are invalid: {invalid_format!r}."
            )
        if len(value) != len(set(value)):
            raise PlannerValidationError("audio.cpp model package IDs must be unique.")
        unsupported = [item for item in value if item not in supported]
        if unsupported:
            raise PlannerValidationError(unknown_models_message(unsupported, supported))
        return list(value)

    @staticmethod
    def _validated_existing_model_ids(
        value: object,
        *,
        supported: set[str],
        source: str,
        allow_empty: bool = False,
    ) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, (list, tuple)) or (not value and not allow_empty):
            raise PlannerValidationError(
                f"audio.cpp {source} model IDs must be a nonempty list of supported IDs."
            )
        invalid = [
            item
            for item in value
            if not isinstance(item, str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,119}", item) is None
            or item not in supported
        ]
        if invalid:
            raise PlannerValidationError(
                f"audio.cpp {source} contains unsupported model package IDs: {invalid!r}."
            )
        if len(value) != len(set(value)):
            raise PlannerValidationError(f"audio.cpp {source} model package IDs must be unique.")
        return list(value)

    @staticmethod
    def _without_withdrawn_models(
        normalized: dict[str, DesiredComponentState], saved: list[str]
    ) -> dict[str, DesiredComponentState]:
        """Drop chosen models that were saved before they were withdrawn."""

        state = normalized.get("audio_cpp")
        chosen = state.options.get("models") if state is not None else None
        withdrawn = set(saved) - set(still_offered(saved))
        if (
            state is None
            or not isinstance(chosen, list)
            or not all(isinstance(model_id, str) for model_id in chosen)
            or not withdrawn.intersection(chosen)
        ):
            return normalized
        models: list[str] = []
        for model_id in chosen:
            models.extend(still_offered([model_id]) if model_id in withdrawn else [model_id])
        options = {**state.options, "models": list(dict.fromkeys(models))}
        return {**normalized, "audio_cpp": state.model_copy(update={"options": options})}

    def _normalize_audio_cpp_model_options(
        self,
        normalized: dict[str, DesiredComponentState],
        *,
        persisted_desired: Mapping[
            str,
            DesiredComponentState | None,
        ]
        | None = None,
    ) -> dict[str, DesiredComponentState]:
        """Resolve additive model requests before any component inspection.

        ``add_models`` is an MCP-only convenience.  Operation plans persist
        the resulting exact ``models`` selection so retries and execution use
        one canonical payload.
        """

        supported: set[str] = set(SUPPORTED_MODEL_IDS)
        persisted_state = (persisted_desired or {}).get("audio_cpp")
        saved = persisted_state.options.get("models") if persisted_state else None
        if isinstance(saved, list):
            normalized = self._without_withdrawn_models(normalized, saved)
            saved = still_offered(saved)
        for component_id, state in normalized.items():
            options = state.options
            model_keys = {"models", "add_models"}.intersection(options)
            if not model_keys:
                continue
            if component_id != "audio_cpp":
                raise PlannerValidationError(
                    "Manager model selections are supported only for audio_cpp."
                )
            if model_keys == {"models", "add_models"}:
                raise PlannerValidationError("Specify either models or add_models, not both.")
            self._validated_model_ids(
                options[next(iter(model_keys))],
                option=next(iter(model_keys)),
                supported=supported,
            )

        state = normalized.get("audio_cpp")
        if state is None or "add_models" not in state.options:
            return normalized
        if not state.present:
            raise PlannerValidationError("audio.cpp add_models requires present=true.")

        requested = self._validated_model_ids(
            state.options["add_models"],
            option="add_models",
            supported=supported,
        )
        actual = self.inspect("audio_cpp").installed_model_ids or ()
        actual_ids = self._validated_existing_model_ids(
            list(actual),
            supported=supported,
            source="installed",
            allow_empty=True,
        )
        persisted_ids = self._validated_existing_model_ids(
            saved,
            supported=supported,
            source="persisted desired",
            allow_empty=True,
        )
        combined: list[str] = []
        for model_id in (*actual_ids, *persisted_ids, *requested):
            if model_id not in combined:
                combined.append(model_id)
        if not combined:
            raise PlannerValidationError(
                "audio.cpp additive model selection must resolve to at least one ID."
            )
        options = copy.deepcopy(
            {
                key: value
                for key, value in (
                    persisted_state.options.items() if persisted_state is not None else ()
                )
                if key not in {"models", "add_models"}
            }
        )
        options.update(
            copy.deepcopy(
                {
                    key: value
                    for key, value in state.options.items()
                    if key not in {"models", "add_models"}
                }
            )
        )
        options["models"] = combined
        normalized["audio_cpp"] = state.model_copy(update={"options": options})
        return normalized

    @staticmethod
    def _other_models(desired: DesiredComponentState, inspection: ComponentInspection) -> bool:
        """Whether an install names other models than those that are there."""

        wanted = desired.options.get("models")
        installed = inspection.installed_model_ids
        return bool(wanted) and installed is not None and set(wanted) != set(installed)

    @staticmethod
    def _other_settings(
        desired: DesiredComponentState,
        stored: DesiredComponentState | None,
    ) -> bool:
        """Whether an install asks for another setting than the saved one."""

        if stored is None:
            return False
        if desired.compute != stored.compute:
            return True
        if desired.quantization is not None and desired.quantization != stored.quantization:
            return True
        # Models are compared with what is installed; the others say how to
        # carry out this one operation.
        passing = {"models", "add_models", "start_after_install", "offline"}
        return any(
            stored.options.get(key) != value
            for key, value in desired.options.items()
            if key not in passing
        )

    def create_plan(
        self,
        *,
        kind: OperationKind,
        desired: dict[str, DesiredComponentState],
        expected_revision: int,
        actual_revision: int,
        persisted_desired: Mapping[
            str,
            DesiredComponentState | None,
        ]
        | None = None,
        interface_language: str | None = None,
    ) -> OperationPlan:
        if expected_revision != actual_revision:
            raise RevisionConflict(expected_revision, actual_revision)
        # Asked of this one operation only, so it is not part of the saved state.
        restart_running = True
        program = desired.get("pandrator")
        if program is not None and "restart_if_running" in program.options:
            options = dict(program.options)
            restart_running = bool(options.pop("restart_if_running"))
            desired = {**desired, "pandrator": program.model_copy(update={"options": options})}
        requested = set(desired)
        normalized = self.normalize_desired(desired)
        normalized = self._normalize_audio_cpp_model_options(
            normalized,
            persisted_desired=persisted_desired,
        )
        inspections: dict[str, ComponentInspection] = {}
        for component_id, state in normalized.items():
            try:
                inspections[component_id] = self.inspect(component_id, state)
            except PlannerValidationError:
                raise
            except ValueError as error:
                # A driver's resolver refusal names the component it refused.
                raise PlannerValidationError(f"{component_id}: {error}") from error
        # Pandrator comes first: an engine may need its Python to be installed.
        ordered_components = list(
            self.registry.resolve_dependencies(
                sorted(
                    (component_id for component_id, state in normalized.items() if state.present),
                    key=lambda component_id: component_id != "pandrator",
                )
            )
        )
        ordered_components.extend(
            component_id for component_id in normalized if component_id not in ordered_components
        )
        task_groups: dict[str, tuple[TaskSpec, ...]] = {}
        confirmations: list[ConfirmationRequirement] = []
        warnings: list[str] = []

        for component_id in ordered_components:
            desired_state = normalized[component_id]
            definition = self.registry.definition(component_id)
            driver = self.registry.driver(component_id)
            inspection = inspections[component_id]
            if inspection.state == ComponentState.UNSUPPORTED and desired_state.present:
                raise PlannerValidationError(inspection.problems[0])

            if desired_state.present:
                if inspection.state == ComponentState.PRESENT and (
                    kind == OperationKind.UPDATE
                    or (
                        kind == OperationKind.INSTALL
                        and (
                            self._other_models(desired_state, inspection)
                            or (
                                component_id in requested
                                and self._other_settings(
                                    desired_state,
                                    (persisted_desired or {}).get(component_id),
                                )
                            )
                        )
                    )
                ):
                    self._require_action(definition, "update")
                    tasks = driver.plan_update(
                        self.context,
                        definition,
                        desired_state,
                        inspection,
                    )
                elif kind == OperationKind.REPAIR or inspection.state == ComponentState.DEGRADED:
                    self._require_action(definition, "repair")
                    tasks = driver.plan_repair(
                        self.context,
                        definition,
                        desired_state,
                        inspection,
                    )
                elif inspection.state in {
                    ComponentState.ABSENT,
                    ComponentState.UNKNOWN,
                }:
                    self._require_action(definition, "install")
                    tasks = driver.plan_install(
                        self.context,
                        definition,
                        desired_state,
                        inspection,
                    )
                else:
                    tasks = ()
                confirmations.extend(_model_refresh_confirmations(definition, tasks))
            elif inspection.state in {
                ComponentState.PRESENT,
                ComponentState.DEGRADED,
            }:
                self._require_action(definition, "remove")
                tasks = driver.plan_remove(
                    self.context,
                    definition,
                    inspection,
                )
                confirmations.append(
                    ConfirmationRequirement(
                        kind="destructive",
                        key=f"remove:{component_id}",
                        message=f"Remove manager-owned files for {definition.label}.",
                    )
                )
            else:
                tasks = ()

            task_groups[component_id] = tasks

        tasks = self._link_component_dependencies(task_groups)
        if self._can_prepare_together(kind, task_groups, inspections):
            tasks = _preparations_first(tasks)
        if interface_language:
            tasks = tuple(
                task.model_copy(
                    update={
                        "inputs": {
                            **task.inputs,
                            "interface_language": str(interface_language)[:64],
                        }
                    }
                )
                if task.kind == "speech_check"
                else task
                for task in tasks
            )
        additional_downloads: list[dict[str, Any]] = []
        pandrator_installation = any(
            task.kind in {"stage_component", "verify_component", "activate_component"}
            for task in task_groups.get("pandrator", ())
        )
        if (
            kind
            in {
                OperationKind.INSTALL,
                OperationKind.UPDATE,
                OperationKind.REPAIR,
            }
            and pandrator_installation
            and not sentence_model_cached(self.context)
        ):
            additional_downloads.append(
                {
                    "id": "sentence-model",
                    "label": SENTENCE_MODEL_LABEL,
                    "bytes": SENTENCE_MODEL_DOWNLOAD_BYTES,
                }
            )
        additional_disk = sum(int(item.get("bytes") or 0) for item in additional_downloads)
        preflight = self.preflight.evaluate(
            desired=normalized,
            tasks=tasks,
            additional_disk_bytes=additional_disk,
        )
        self.preflight.require_success(preflight)
        warnings.extend(check.message for check in preflight if check.status == "warning")
        if tasks:
            preflight_task = TaskSpec(
                id="operation:preflight",
                kind="preflight_operation",
                label="Recheck host prerequisites",
                resource_locks=("host:preflight",),
                inputs={"planned_checks": [check.model_dump(mode="json") for check in preflight]},
            )
            needs_pixi = any(
                task.kind in _PIXI_STAGES
                and task.component_id is not None
                and "pixi" in self.registry.definition(task.component_id).required_runtime_tools
                for task in tasks
            )
            pixi_asset = None
            if needs_pixi:
                try:
                    pixi_asset = pixi_asset_for(
                        self.context.system,
                        self.context.architecture,
                    )
                except ManagerError:
                    pixi_asset = None
            pixi_task = (
                TaskSpec(
                    id="runtime:pixi",
                    kind="ensure_runtime_tool",
                    label=f"Ensure verified Pixi {PIXI_VERSION}",
                    dependencies=(preflight_task.id,),
                    resource_locks=("runtime-tool:pixi",),
                    estimated_download_bytes=(
                        pixi_asset.size_bytes if pixi_asset is not None else 0
                    ),
                    estimated_disk_bytes=(
                        pixi_asset.size_bytes + unpacked_archive_bytes(pixi_asset.size_bytes)
                        if pixi_asset is not None
                        else 0
                    ),
                    inputs={"tool": "pixi", "version": PIXI_VERSION},
                )
                if needs_pixi
                else None
            )
            adjusted_tasks: list[TaskSpec] = []
            for task in tasks:
                dependencies = list(task.dependencies)
                if not dependencies:
                    dependencies.append(preflight_task.id)
                if (
                    pixi_task is not None
                    and task.kind in _PIXI_STAGES
                    and task.component_id is not None
                    and "pixi" in self.registry.definition(task.component_id).required_runtime_tools
                ):
                    dependencies.append(pixi_task.id)
                unique_dependencies = tuple(dict.fromkeys(dependencies))
                adjusted_tasks.append(
                    task.model_copy(update={"dependencies": unique_dependencies})
                    if unique_dependencies != task.dependencies
                    else task
                )
            tasks = (
                preflight_task,
                *((pixi_task,) if pixi_task is not None else ()),
                *adjusted_tasks,
            )
        pandrator_desired = normalized.get("pandrator")
        start_requested = (
            pandrator_desired is not None
            and pandrator_desired.present
            and bool(pandrator_desired.options.get("start_after_install", False))
        )
        if start_requested:
            pandrator_inspection = inspections["pandrator"]
            first_installation = kind == OperationKind.INSTALL and pandrator_inspection.state in {
                ComponentState.ABSENT,
                ComponentState.UNKNOWN,
            }
            tasks = (
                *tasks,
                TaskSpec(
                    id="pandrator:start",
                    kind="start_application",
                    label="Start Pandrator",
                    component_id="pandrator",
                    dependencies=tuple(task.id for task in tasks),
                    resource_locks=("service:pandrator",),
                    inputs={
                        "failure_policy": (
                            "report_without_rollback" if first_installation else "rollback"
                        )
                    },
                ),
            )
        if (
            not start_requested
            and restart_running
            and any(task.id == "pandrator:activate" for task in tasks)
            and inspections["pandrator"].state in {ComponentState.PRESENT, ComponentState.DEGRADED}
        ):
            # Whoever asked, the old version does not go on running unnoticed.
            tasks = (
                *tasks,
                TaskSpec(
                    id="pandrator:start",
                    kind="start_application",
                    label="Restart Pandrator if it is running",
                    component_id="pandrator",
                    dependencies=tuple(task.id for task in tasks),
                    resource_locks=("service:pandrator",),
                    inputs={"failure_policy": "rollback", "only_if_running": True},
                ),
            )
        if (
            start_requested
            and additional_downloads
            and any(task.id == "pandrator:start" for task in tasks)
        ):
            tasks = (
                *tasks,
                TaskSpec(
                    id="pandrator:sentence-model",
                    kind="download_sentence_model",
                    label=SENTENCE_MODEL_TASK_LABEL,
                    component_id="pandrator",
                    dependencies=("pandrator:start",),
                    resource_locks=("component:pandrator",),
                    inputs={"weight": int(additional_downloads[0]["bytes"])},
                ),
            )
        if not tasks:
            warnings.append("The requested state already matches the inspected host.")
        elif any(task.id == "pandrator:activate" for task in tasks):
            interrupted = stop_warning(self.running_work())
            if interrupted is not None:
                warnings.append(interrupted)
        created_at = datetime.fromtimestamp(self.context.clock.time(), timezone.utc)
        expires_at = created_at + timedelta(seconds=self.plan_ttl_seconds)
        plan_id = str(uuid.uuid4())
        plan_payload: dict[str, Any] = {
            "id": plan_id,
            "kind": kind.value,
            "workspace": str(self.context.layout.workspace),
            "expected_revision": expected_revision,
            "desired": {
                key: value.model_dump(mode="json") for key, value in sorted(normalized.items())
            },
            "inspections": {
                key: value.model_dump(mode="json") for key, value in sorted(inspections.items())
            },
            "tasks": [task.model_dump(mode="json") for task in tasks],
            "preflight": [check.model_dump(mode="json") for check in preflight],
            "confirmations": [requirement.model_dump(mode="json") for requirement in confirmations],
            "warnings": warnings,
            "additional_downloads": additional_downloads,
            "created_at": created_at.isoformat(),
            "expires_at": expires_at.isoformat(),
        }
        digest = hashlib.sha256(
            json.dumps(
                plan_payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        return OperationPlan(
            id=plan_id,
            kind=kind,
            workspace=str(self.context.layout.workspace),
            expected_revision=expected_revision,
            desired=normalized,
            inspections=inspections,
            tasks=tasks,
            preflight=preflight,
            confirmations=tuple(confirmations),
            warnings=tuple(warnings),
            impacts={"downloads": additional_downloads} if additional_downloads else {},
            estimated_download_bytes=sum(task.estimated_download_bytes for task in tasks)
            + additional_disk,
            estimated_disk_bytes=sum(task.estimated_disk_bytes for task in tasks) + additional_disk,
            created_at=created_at,
            expires_at=expires_at,
            digest=digest,
        )

    def _can_prepare_together(
        self,
        kind: OperationKind,
        task_groups: Mapping[str, tuple[TaskSpec, ...]],
        inspections: Mapping[str, ComponentInspection],
    ) -> bool:
        """Whether everything can be downloaded before the first thing changes.

        Speech models are downloaded with Pandrator's Python, and some components
        need another one. What they need has to be there and in order already.
        """

        changed = {component_id for component_id, tasks in task_groups.items() if tasks}
        needed = {"pandrator"}.union(
            *(self.registry.definition(component_id).dependencies for component_id in changed)
        )
        return kind != OperationKind.REPAIR and all(
            inspections[component_id].state == ComponentState.PRESENT
            for component_id in changed & needed
        )

    @staticmethod
    def _require_action(definition, action: str) -> None:
        if action not in definition.supported_actions:
            raise PlannerValidationError(
                f"{definition.label} does not yet support the '{action}' "
                "operation in Pandrator Manager."
            )

    def _link_component_dependencies(
        self,
        task_groups: dict[str, tuple[TaskSpec, ...]],
    ) -> tuple[TaskSpec, ...]:
        linked: list[TaskSpec] = []
        ordered: list[str] = []

        def visit(component_id: str) -> None:
            if component_id in ordered:
                return
            for dependency in self.registry.definition(component_id).dependencies:
                if dependency in task_groups:
                    visit(dependency)
            ordered.append(component_id)

        for component_id in task_groups:
            visit(component_id)
        for component_id in ordered:
            tasks = task_groups[component_id]
            if not tasks:
                continue
            definition = self.registry.definition(component_id)
            dependency_tasks = tuple(
                task_groups[dependency][-1].id
                for dependency in definition.dependencies
                if task_groups.get(dependency)
            )
            if dependency_tasks:
                first = tasks[0].model_copy(
                    update={
                        "dependencies": tuple(
                            dict.fromkeys((*tasks[0].dependencies, *dependency_tasks))
                        )
                    }
                )
                tasks = (first, *tasks[1:])
            linked.extend(tasks)
        return tuple(linked)
