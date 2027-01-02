"""Built-in component metadata and conservative marker-based inspection."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Literal

from pandrator_manager.audio_cpp_packages import unknown_models_message
from pandrator_manager.components.audiocpp import (
    AUDIO_CPP_PORT,
    AUDIO_CPP_VERSION,
    MODEL_PACKAGES,
    SUPPORTED_MODEL_IDS,
    TOOLS_KIND,
    component_download_bytes,
    component_packages,
    host_runs_tools,
    resolve_assets,
    source_markers_for,
    tools_missing,
)
from pandrator_manager.components.audiocpp_kokoro import kokoro_japanese_download_bytes
from pandrator_manager.components.catalog import presentation_for
from pandrator_manager.components.crispasr import resolve_asset
from pandrator_manager.components.host import resolve_auto_compute, vulkan_requires_quantized_models
from pandrator_manager.components.kept_downloads import is_kept
from pandrator_manager.components.registry import ComponentRegistry
from pandrator_manager.components.slots import active_component_metadata, active_component_path
from pandrator_manager.components.text_recognition import (
    COMPONENT_ID as TEXT_RECOGNITION,
)
from pandrator_manager.components.text_recognition import (
    RECEIPT_NAME,
    WORKER_NAME,
    component_revision,
    model_bytes,
    package_sizes,
)
from pandrator_manager.context import ManagerContext
from pandrator_manager.errors import ManagerError
from pandrator_manager.models import (
    PREPARING_KINDS,
    ComponentDefinition,
    ComponentInspection,
    ComponentState,
    ComputeVariant,
    DesiredComponentState,
    ResolvedComponentState,
    TaskSpec,
)
from pandrator_manager.provider_policy import provider_metadata_for
from pandrator_manager.release_tags import is_newer, newest_release, release_of_version

_AUDIO_CPP_MODEL_RECEIPT_MAX_BYTES = 64 * 1024
_COMMIT_ID = re.compile(r"[0-9a-f]{7,40}")

# The sentence model Pandrator downloads with its first narration. Keep these
# in step with pandrator/logic/sentence_segmenter_assets.py.
SENTENCE_MODEL_FILES: tuple[tuple[str, str, str, int], ...] = (
    (
        "segment-any-text/sat-12l-sm",
        "model_optimized.onnx",
        "d70c72a9331b2d5a9e82baad00c64964a23a09bb",
        556_287_754,
    ),
    (
        "segment-any-text/sat-12l-sm",
        "config.json",
        "d70c72a9331b2d5a9e82baad00c64964a23a09bb",
        967,
    ),
    (
        "facebookAI/xlm-roberta-base",
        "tokenizer.json",
        "e73636d4f797dec63c3081bb6ed5c7b0bb3f2089",
        9_096_718,
    ),
)
SENTENCE_MODEL_DOWNLOAD_BYTES = sum(item[3] for item in SENTENCE_MODEL_FILES)
SENTENCE_MODEL_LABEL = "Finding sentences in 85 languages"
SENTENCE_MODEL_TASK_LABEL = "Download the model that finds sentences"


def sentence_model_cached(context: ManagerContext) -> bool:
    """Whether the installation's cache holds the sentence model files.

    All files of one repository must come from one snapshot folder, each not
    empty. Pandrator goes on using a revision that is already in its cache, so
    that folder may be the pinned revision or any older snapshot.
    """

    cache = context.environment.get("HF_HUB_CACHE")
    cache_root = Path(cache) if cache else (context.layout.cache / "huggingface" / "hub")
    repositories: dict[str, list[str]] = {}
    for repository, filename, _revision, _size in SENTENCE_MODEL_FILES:
        repositories.setdefault(repository, []).append(filename)
    for repository, filenames in repositories.items():
        snapshots = cache_root / ("models--" + repository.replace("/", "--")) / "snapshots"
        try:
            found = any(
                all(
                    (folder / filename).is_file() and (folder / filename).stat().st_size > 0
                    for filename in filenames
                )
                for folder in sorted(path for path in snapshots.iterdir() if path.is_dir())
            )
        except OSError:
            found = False
        if not found:
            return False
    return True


class MarkerComponentDriver:
    driver_id = "marker"

    @staticmethod
    def inspection_source_markers(
        context: ManagerContext,
        definition: ComponentDefinition,
    ) -> tuple[str, ...]:
        del context
        return definition.source_markers

    def inspect(
        self,
        context: ManagerContext,
        definition: ComponentDefinition,
        desired: DesiredComponentState | None,
    ) -> ComponentInspection:
        supported_systems = {value.casefold() for value in definition.supported_systems}
        supported_architectures = {value.casefold() for value in definition.supported_architectures}
        if (
            context.system.casefold() not in supported_systems
            or context.architecture.casefold() not in supported_architectures
        ):
            return ComponentInspection(
                component_id=definition.id,
                state=ComponentState.UNSUPPORTED,
                desired=desired,
                problems=(
                    f"{definition.label} is not supported on "
                    f"{context.system}/{context.architecture}.",
                ),
            )

        active = active_component_path(context.layout, definition.id)
        active_metadata = active_component_metadata(context.layout, definition.id)
        pointer_revision = active_metadata.get("revision") if active_metadata is not None else None
        pointer_version = (
            active_metadata.get("version")
            if active_metadata is not None and pointer_revision is not None
            else None
        )
        pointer_revision = pointer_revision or (
            active_metadata.get("version") if active_metadata is not None else None
        )
        source_markers = self.inspection_source_markers(context, definition)
        active_evidence = tuple(
            f"slot:{marker}"
            for marker in source_markers
            if active is not None and (active / marker).exists()
        )
        legacy_evidence = tuple(
            marker for marker in definition.markers if (context.layout.root / marker).exists()
        )
        if active is not None and source_markers and len(active_evidence) == len(source_markers):
            evidence = active_evidence
            state = ComponentState.PRESENT
            problems = ()
            # Component slots do not currently carry a separate semantic
            # release version. Preserve the exact pointer value as a
            # revision, but never infer metadata for legacy/manual installs.
            installed_version = pointer_version
            installed_revision = pointer_revision
        elif active_evidence:
            evidence = active_evidence
            state = ComponentState.DEGRADED
            problems = ("The active component slot is incomplete.",)
            installed_version = pointer_version
            installed_revision = pointer_revision
        elif legacy_evidence:
            evidence = legacy_evidence
            state = (
                ComponentState.PRESENT
                if len(legacy_evidence) == len(definition.markers)
                else ComponentState.DEGRADED
            )
            problems = (
                ()
                if state == ComponentState.PRESENT
                else ("Only part of the legacy component installation was found.",)
            )
            installed_version = None
            installed_revision = None
        elif not definition.markers and not definition.source_markers:
            evidence = ()
            state = ComponentState.UNKNOWN
            problems = ("No inspection markers are defined.",)
            installed_version = None
            installed_revision = None
        else:
            evidence = ()
            state = ComponentState.ABSENT
            problems = ()
            installed_version = None
            installed_revision = None
        resolved = self.resolve(context, definition, desired) if desired else None
        return ComponentInspection(
            component_id=definition.id,
            state=state,
            desired=desired,
            resolved=resolved,
            installed_version=installed_version,
            installed_revision=installed_revision,
            evidence=evidence,
            problems=problems,
        )

    def resolve(
        self,
        context: ManagerContext,
        definition: ComponentDefinition,
        desired: DesiredComponentState,
    ) -> ResolvedComponentState:
        requested = desired.compute
        supported = definition.compute_variants
        if requested == ComputeVariant.AUTO:
            compute = resolve_auto_compute(context, definition)
        elif requested in supported:
            compute = requested
        else:
            raise ValueError(
                f"{definition.label} does not support compute variant {requested.value}."
            )
        options = dict(desired.options)
        selected_values: dict[str, str] = {}
        quantization = desired.quantization
        for option in definition.install_options:
            value = (
                quantization if option.state_field == "quantization" else options.get(option.key)
            )
            selected_value = str(value or option.default)
            if definition.id == "qwen_tts" and option.key == "initial_model":
                # The original Manager catalogue used ``custom_voice`` and
                # exposed ``both`` even though the service CLI accepts only
                # ``base`` or ``customvoice``. Existing persisted selections
                # must remain loadable; the second family is now acquired
                # lazily by the service when Pandrator first requests it.
                selected_value = {
                    "custom_voice": "customvoice",
                    "both": "base",
                }.get(selected_value.casefold(), selected_value.casefold())
            selected_values[option.key] = selected_value
        for option in definition.install_options:
            value = selected_values[option.key]
            selected = next(
                (choice for choice in option.choices if choice.value == value),
                None,
            )
            if selected is None:
                raise ValueError(
                    f"{definition.label} does not support {option.label} value {value!r}."
                )
            for dependency, allowed in selected.requires.items():
                if selected_values.get(dependency) not in allowed:
                    raise ValueError(
                        f"{selected.label} is not available with the selected "
                        f"{dependency.replace('_', ' ')}."
                    )
            if option.state_field == "quantization":
                quantization = value
            else:
                options[option.key] = value
        if (
            definition.id == "qwen_tts"
            and requested == ComputeVariant.AUTO
            and compute == ComputeVariant.VULKAN
            and str(quantization or "").casefold() == "f16"
            and vulkan_requires_quantized_models(context)
        ):
            # Polaris-class cards can run Q8 Qwen models through Vulkan, but
            # advertise no native FP16 support and have been observed exiting
            # inside KoboldCpp on the first F16 synthesis request.  Preserve
            # explicit expert selections while making Automatic fail safe.
            compute = ComputeVariant.CPU
        return ResolvedComponentState(
            compute=compute,
            quantization=quantization,
            platform=context.platform_id,
            options=options,
        )

    @staticmethod
    def _task(
        definition: ComponentDefinition,
        suffix: str,
        label: str,
        *,
        dependencies: tuple[str, ...] = (),
        kind: str,
        inputs: dict | None = None,
    ) -> TaskSpec:
        return TaskSpec(
            id=f"{definition.id}:{suffix}",
            kind=kind,
            label=label,
            component_id=definition.id,
            dependencies=dependencies,
            resource_locks=definition.resource_locks,
            # A component's catalogue estimate describes the acquisition/staged
            # payload once. Repeating it on verify, activate, and validation
            # tasks would multiply both the plan total and disk preflight.
            estimated_download_bytes=(
                definition.estimated_download_bytes or 0
                if kind in {"stage_component", "stage_crispasr", "stage_audio_cpp"}
                else 0
            ),
            estimated_disk_bytes=(
                definition.estimated_installed_bytes or 0
                if kind in {"stage_component", "stage_crispasr", "stage_audio_cpp"}
                else 0
            ),
            inputs=inputs or {},
        )

    def plan_install(
        self,
        context: ManagerContext,
        definition: ComponentDefinition,
        desired: DesiredComponentState,
        inspection: ComponentInspection,
    ) -> tuple[TaskSpec, ...]:
        if definition.id == "crispasr":
            return CrispASRComponentDriver().plan_install(
                context,
                definition,
                desired,
                inspection,
            )
        if definition.id == TEXT_RECOGNITION:
            return TextRecognitionComponentDriver().plan_install(
                context,
                definition,
                desired,
                inspection,
            )
        return self._install_tasks(context, definition, desired, inspection, repair=False)

    def _install_tasks(
        self,
        context: ManagerContext,
        definition: ComponentDefinition,
        desired: DesiredComponentState,
        inspection: ComponentInspection,
        *,
        repair: bool,
    ) -> tuple[TaskSpec, ...]:
        resolved = self.resolve(context, definition, desired)
        stage = self._task(
            definition,
            "stage",
            f"Stage {definition.label}",
            kind="stage_component",
            inputs={
                "repo_url": definition.repo_url,
                "source_revision": definition.source_revision,
                "resolved": resolved.model_dump(mode="json"),
                **self._release_inputs(context, definition, inspection, repair=repair),
            },
        )
        verify = self._task(
            definition,
            "verify",
            f"Verify {definition.label}",
            kind="verify_component",
            dependencies=(stage.id,),
            inputs=(
                # While the present version goes on working. A first one has none.
                {"prepare_environment": True}
                if definition.id == "pandrator"
                and inspection.state in {ComponentState.PRESENT, ComponentState.DEGRADED}
                else None
            ),
        )
        activate = self._task(
            definition,
            "activate",
            f"Activate {definition.label}",
            kind="activate_component",
            dependencies=(verify.id,),
        )
        if definition.service_key:
            validate = self._task(
                definition,
                "validate-service",
                f"Validate {definition.label} service",
                kind="validate_service",
                dependencies=(activate.id,),
            )
            return stage, verify, activate, validate
        return stage, verify, activate

    def plan_update(
        self,
        context: ManagerContext,
        definition: ComponentDefinition,
        desired: DesiredComponentState,
        inspection: ComponentInspection,
    ) -> tuple[TaskSpec, ...]:
        return self._plan_replacement(
            context,
            definition,
            desired,
            inspection,
        )

    def plan_repair(
        self,
        context: ManagerContext,
        definition: ComponentDefinition,
        desired: DesiredComponentState,
        inspection: ComponentInspection,
    ) -> tuple[TaskSpec, ...]:
        return self._plan_replacement(
            context,
            definition,
            desired,
            inspection,
            repair=definition.id == "pandrator",
        )

    @staticmethod
    def _release_inputs(
        context: ManagerContext,
        definition: ComponentDefinition,
        inspection: ComponentInspection,
        *,
        repair: bool,
    ) -> dict[str, Any]:
        """Name the release Pandrator is staged from, and the commit to keep.

        Install and update take the newest release. Repair takes what is
        installed: the release of that version, or the installed commit when it
        is another one. So does an update that finds no newer release, because
        an older version could meet a database a newer one has changed.
        """

        if definition.id != "pandrator" or not definition.repo_url:
            return {}
        repository = str(definition.repo_url)
        # Imported here: the update check imports the component catalogue.
        from pandrator_manager.updates import checked_out_commit, installed_pandrator

        revision = str(
            inspection.installed_revision or checked_out_commit(context) or ""
        ).casefold()
        kept = revision if _COMMIT_ID.fullmatch(revision) else None
        try:
            installed = inspection.installed_version or installed_pandrator(context)
            release = None
            restoring = repair and bool(installed or kept)
            if not restoring:
                release = newest_release(context, repository)
                restoring = bool(release and installed and not is_newer(release.version, installed))
            if restoring:
                release = release_of_version(context, repository, installed) if installed else None
                if release is None and kept is None:
                    raise ManagerError(
                        "no_release_for_installed",
                        f"Pandrator {installed} is not among the released versions in "
                        f"{repository}, so its source cannot be fetched again. Nothing was "
                        "changed. Update once a newer version is released.",
                        {"installed_version": installed},
                        409,
                    )
            else:
                kept = None
                if release is None:
                    raise ManagerError(
                        "no_release_found",
                        f"No released version of Pandrator is tagged in {repository}.",
                        {"repo_url": repository},
                        503,
                    )
        except ManagerError:
            raise
        except Exception as error:
            raise ManagerError(
                "release_lookup_failed",
                f"The released versions of Pandrator could not be read from {repository}.",
                {"error_type": type(error).__name__},
                503,
            ) from error
        return {
            "release_tag": release.name if release else None,
            "release_version": release.version if release else installed,
            "release_object": release.object_id if release else None,
            "keep_installed_revision": kept,
        }

    def _plan_replacement(
        self,
        context: ManagerContext,
        definition: ComponentDefinition,
        desired: DesiredComponentState,
        inspection: ComponentInspection,
        *,
        repair: bool = False,
    ) -> tuple[TaskSpec, ...]:
        # Only Pandrator repairs to another version than it installs.
        install = (
            self._install_tasks(context, definition, desired, inspection, repair=True)
            if repair
            else self.plan_install(context, definition, desired, inspection)
        )
        if not definition.service_key:
            return install
        # The service goes on until its new version is there and has been verified.
        prepared = tuple(task for task in install if task.kind in PREPARING_KINDS)
        change, *rest = install[len(prepared) :]
        stop = self._stop_task(definition, dependencies=(prepared[-1].id,))
        change = change.model_copy(update={"dependencies": (*change.dependencies, stop.id)})
        return *prepared, stop, change, *rest

    def _stop_task(
        self, definition: ComponentDefinition, *, dependencies: tuple[str, ...] = ()
    ) -> TaskSpec:
        return self._task(
            definition,
            "stop",
            f"Stop {definition.label}",
            kind="stop_service",
            dependencies=dependencies,
            # Pandrator reads here that this Manager looks for work before it stops it.
            inputs={"waits_for_work": True},
        )

    def plan_remove(
        self,
        context: ManagerContext,
        definition: ComponentDefinition,
        inspection: ComponentInspection,
    ) -> tuple[TaskSpec, ...]:
        stop = self._stop_task(definition)
        remove = self._task(
            definition,
            "remove",
            f"Remove {definition.label}",
            kind="remove_owned_component",
            dependencies=(stop.id,),
            inputs={"owned_paths": definition.owned_paths},
        )
        return stop, remove


class CrispASRComponentDriver(MarkerComponentDriver):
    """Install the pinned native CrispASR asset instead of cloning a repository."""

    driver_id = "crispasr"

    def plan_install(
        self,
        context: ManagerContext,
        definition: ComponentDefinition,
        desired: DesiredComponentState,
        inspection: ComponentInspection,
    ) -> tuple[TaskSpec, ...]:
        del inspection
        resolved = self.resolve(context, definition, desired)
        asset, effective = resolve_asset(context, desired.compute, definition)
        stage = self._task(
            definition,
            "stage",
            f"Download and stage {definition.label}",
            kind="stage_crispasr",
            inputs={
                "asset": {
                    "url": asset.url,
                    "filename": asset.name,
                    "sha256": asset.sha256,
                    "runtime_variant": asset.runtime_variant.value,
                    "compiled_backends": list(asset.compiled_backends),
                    "size_bytes": asset.size_bytes,
                },
                "requested_compute": desired.compute.value,
                "effective_compute": effective.value,
                "resolved": resolved.model_dump(mode="json"),
                "offline": bool(desired.options.get("offline")),
            },
        )
        stage = stage.model_copy(
            update={
                "estimated_download_bytes": asset.size_bytes,
                "estimated_disk_bytes": asset.size_bytes + asset.unpacked_bytes,
            }
        )
        verify = self._task(
            definition,
            "verify",
            f"Verify {definition.label}",
            kind="verify_component",
            dependencies=(stage.id,),
        )
        activate = self._task(
            definition,
            "activate",
            f"Activate {definition.label}",
            kind="activate_component",
            dependencies=(verify.id,),
        )
        return stage, verify, activate


class TextRecognitionComponentDriver(MarkerComponentDriver):
    """Install the models that read scanned pages, with a Python of their own."""

    driver_id = TEXT_RECOGNITION

    def plan_install(
        self,
        context: ManagerContext,
        definition: ComponentDefinition,
        desired: DesiredComponentState,
        inspection: ComponentInspection,
    ) -> tuple[TaskSpec, ...]:
        del inspection
        resolved = self.resolve(context, definition, desired)
        packages = package_sizes(context.system)
        stage = self._task(
            definition,
            "stage",
            f"Download and stage {definition.label}",
            kind="stage_text_recognition",
            inputs={
                "revision": component_revision(),
                "resolved": resolved.model_dump(mode="json"),
            },
        ).model_copy(
            update={
                "estimated_download_bytes": packages.download_bytes + model_bytes(),
                "estimated_disk_bytes": packages.installed_bytes + model_bytes(),
            }
        )
        verify = self._task(
            definition,
            "verify",
            f"Verify {definition.label}",
            kind="verify_component",
            dependencies=(stage.id,),
        )
        activate = self._task(
            definition,
            "activate",
            f"Activate {definition.label}",
            kind="activate_component",
            dependencies=(verify.id,),
        )
        return stage, verify, activate


class AudioCppComponentDriver(MarkerComponentDriver):
    """Install the pinned audio.cpp runtime and selected model packages."""

    driver_id = "audio_cpp"

    def inspect(
        self,
        context: ManagerContext,
        definition: ComponentDefinition,
        desired: DesiredComponentState | None,
    ) -> ComponentInspection:
        inspection = super().inspect(context, definition, desired)
        active = active_component_path(context.layout, definition.id)
        models = self.installed_model_ids(active) if active else None
        update: dict = {"installed_model_ids": models}
        if (
            active is not None
            and inspection.state == ComponentState.PRESENT
            and tools_missing(context, active)
        ):
            # Not broken: speech works. An update adds the missing program.
            update["problems"] = (
                *inspection.problems,
                "An update is needed for music, voice separation and word "
                "timing. Review the update to add them.",
            )
        return inspection.model_copy(update=update)

    @staticmethod
    def installed_model_ids(active: Path) -> tuple[str, ...] | None:
        """Read active package evidence rather than treating desired state as installed."""
        try:
            config = json.loads((active / "server.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(config, dict) or not isinstance(config.get("models"), list):
            return None
        configured = {
            item.get("id")
            for item in config["models"]
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        }
        # A model counts only with the components it runs on.
        return tuple(
            package.id
            for package in MODEL_PACKAGES.values()
            if package.id in configured
            and all(
                path.is_file()
                for item in (package, *component_packages((package.id,)))
                for path in item.required_paths(active / "models")
            )
        )

    @staticmethod
    def _model_refreshes(
        context: ManagerContext,
        definition: ComponentDefinition,
        retained_model_ids: list[str],
    ) -> list[str]:
        """Return retained packages without a receipt matching their pinned digests."""
        active = active_component_path(context.layout, definition.id)
        refreshes: list[str] = []
        for model_id in retained_model_ids:
            package = MODEL_PACKAGES[model_id]
            if active is None:
                refreshes.append(model_id)
                continue
            marker = package.marker_path(active / "models")
            try:
                with marker.open("rb") as handle:
                    if os.fstat(handle.fileno()).st_size > _AUDIO_CPP_MODEL_RECEIPT_MAX_BYTES:
                        raise ValueError("audio.cpp model receipt exceeds the size limit")
                    raw = handle.read(_AUDIO_CPP_MODEL_RECEIPT_MAX_BYTES)
                    final_size = os.fstat(handle.fileno()).st_size
                    if final_size > _AUDIO_CPP_MODEL_RECEIPT_MAX_BYTES or len(raw) != final_size:
                        raise ValueError("audio.cpp model receipt is incomplete or too large")
                receipt = json.loads(raw)
            except (OSError, ValueError):
                refreshes.append(model_id)
                continue

            provenance = receipt.get("provenance") if isinstance(receipt, dict) else None
            expected_sha256 = dict(zip(package.files, package.sha256, strict=True))
            if (
                not isinstance(receipt, dict)
                or receipt.get("package_id") != package.id
                or not isinstance(provenance, dict)
                or provenance.get("digest_verified") is not True
                or provenance.get("sha256") != expected_sha256
            ):
                refreshes.append(model_id)
        return refreshes

    @staticmethod
    def inspection_source_markers(
        context: ManagerContext,
        definition: ComponentDefinition,
    ) -> tuple[str, ...]:
        del definition
        return source_markers_for(context.system)

    def resolve(
        self,
        context: ManagerContext,
        definition: ComponentDefinition,
        desired: DesiredComponentState,
    ) -> ResolvedComponentState:
        resolved = super().resolve(context, definition, desired)
        models = desired.options.get("models")
        if models is None or not isinstance(models, list):
            raise ValueError(
                "audio.cpp needs a model selection: send options.models (the "
                "full list) or options.add_models (models to add)."
            )
        selected = list(models)
        if not selected:
            raise ValueError("audio.cpp option 'models' must be a nonempty list.")
        unsupported = [
            value
            for value in selected
            if not isinstance(value, str) or value not in SUPPORTED_MODEL_IDS
        ]
        if unsupported:
            raise ValueError(unknown_models_message(map(str, unsupported), SUPPORTED_MODEL_IDS))
        if len(selected) != len(set(selected)):
            raise ValueError("audio.cpp model package IDs must be unique.")
        resolved = resolved.model_copy(update={"options": {**resolved.options, "models": selected}})
        # Resolve the artifact separately so unsupported platform/backend pairs
        # fail during plan construction, before any task can be executed.
        resolve_assets(context, desired.compute, definition)
        return resolved

    def plan_install(
        self,
        context: ManagerContext,
        definition: ComponentDefinition,
        desired: DesiredComponentState,
        inspection: ComponentInspection,
    ) -> tuple[TaskSpec, ...]:
        resolved = self.resolve(context, definition, desired)
        assets, effective = resolve_assets(context, desired.compute, definition)
        # A system too old for the tools archive still gets speech.
        usable = tuple(
            asset for asset in assets if asset.kind != TOOLS_KIND or host_runs_tools(asset)
        )
        tools_skipped = len(usable) != len(assets)
        assets = usable
        selected_models = list(resolved.options["models"])
        installed_models = set(inspection.installed_model_ids or ())
        has_verified_install = (
            inspection.state in {ComponentState.PRESENT, ComponentState.DEGRADED}
            and inspection.installed_model_ids is not None
        )
        if not has_verified_install:
            installed_models.clear()
        added_models = [
            model_id for model_id in selected_models if model_id not in installed_models
        ]
        retained_models = [model_id for model_id in selected_models if model_id in installed_models]
        model_refreshes = self._model_refreshes(
            context,
            definition,
            retained_models,
        )
        removed_models = [
            model_id for model_id in installed_models if model_id not in set(selected_models)
        ]
        stage = self._task(
            definition,
            "stage",
            f"Download, install, and stage {definition.label}",
            kind="stage_audio_cpp",
            inputs={
                "assets": [
                    {
                        "url": asset.url,
                        "filename": asset.name,
                        "sha256": asset.sha256,
                        "runtime_variant": asset.runtime_variant.value,
                        "kind": asset.kind,
                        "minimum_glibc": asset.minimum_glibc,
                        "size_bytes": asset.size_bytes,
                    }
                    for asset in assets
                ],
                "version": assets[0].version,
                "tools_skipped": tools_skipped,
                "requested_compute": desired.compute.value,
                "effective_compute": effective.value,
                "models": selected_models,
                "kokoro_japanese": resolved.options.get("kokoro_japanese") == "enabled",
                "drama3_memory": resolved.options.get("drama3_memory", "native"),
                "model_changes": {
                    "add": added_models,
                    "remove": removed_models,
                    "retain": retained_models,
                },
                "model_refreshes": model_refreshes,
                "offline": bool(desired.options.get("offline")),
                "resolved": resolved.model_dump(mode="json"),
            },
        )
        model_sizes = {
            model.id: int(model.estimated_download_bytes or 0) for model in definition.models
        }
        models_to_download = list(dict.fromkeys([*added_models, *model_refreshes]))
        # A package kept from a failed attempt is on this disk already.
        model_download_bytes = sum(
            model_sizes[model_id]
            for model_id in models_to_download
            if not is_kept(context.layout, model_id)
        )
        model_download_bytes += sum(
            component_download_bytes(component.id)
            for component in component_packages(models_to_download)
            if not is_kept(context.layout, component.id)
        )
        active = active_component_path(context.layout, definition.id)
        previous_compute: ComputeVariant | None = None
        if has_verified_install:
            receipt: dict = {}
            if active is not None:
                try:
                    loaded = json.loads((active / "install.json").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    loaded = {}
                if isinstance(loaded, dict):
                    receipt = loaded
            recorded = receipt.get("effective_backend")
            if isinstance(recorded, str) and recorded:
                try:
                    previous_compute = ComputeVariant(recorded)
                except ValueError:
                    previous_compute = None
            if previous_compute is None and inspection.resolved is not None:
                previous_compute = inspection.resolved.compute
        runtime_refresh = (
            not has_verified_install
            or previous_compute != resolved.compute
            or AUDIO_CPP_VERSION not in str(inspection.installed_revision or "")
            or (active is not None and tools_missing(context, active))
        )
        runtime_assets = list(assets) if runtime_refresh else []
        runtime_download = sum(asset.size_bytes for asset in runtime_assets)
        runtime_disk = sum(asset.size_bytes + asset.unpacked_bytes for asset in runtime_assets)
        kokoro_count = sum(
            MODEL_PACKAGES[model_id].family == "kokoro_tts" for model_id in selected_models
        )
        japanese = resolved.options.get("kokoro_japanese") == "enabled" and kokoro_count > 0
        japanese_download = kokoro_japanese_download_bytes(context.system) if japanese else 0
        # Reserve archive, dictionary staging, derived GGUFs and native runtime
        # extraction. The cache avoids repeat transfers; this remains an estimate.
        japanese_disk = (2 + kokoro_count) * 1024**3 if japanese else 0
        stage = stage.model_copy(
            update={
                "estimated_download_bytes": model_download_bytes
                + runtime_download
                + japanese_download,
                "estimated_disk_bytes": int(model_download_bytes * 1.25)
                + runtime_disk
                + japanese_disk,
            }
        )
        verify = self._task(
            definition,
            "verify",
            f"Verify {definition.label}",
            kind="verify_component",
            dependencies=(stage.id,),
        )
        activate = self._task(
            definition,
            "activate",
            f"Activate {definition.label}",
            kind="activate_component",
            dependencies=(verify.id,),
        )
        validate = self._task(
            definition,
            "validate-service",
            f"Validate {definition.label} service",
            kind="validate_service",
            dependencies=(activate.id,),
        )
        speech_check = TaskSpec(
            id=f"{definition.id}:speech-check",
            kind="speech_check",
            label="Say a first sentence",
            component_id=definition.id,
            dependencies=(validate.id,),
            resource_locks=definition.resource_locks,
            inputs={"weight": 20_000_000},
        )
        return stage, verify, activate, validate, speech_check


def _component(
    component_id: str,
    label: str,
    *,
    path: str,
    markers: tuple[str, ...],
    source_markers: tuple[str, ...],
    compute: tuple[ComputeVariant, ...],
    repo_url: str | None = None,
    source_revision: str | None = None,
    port: int | None = None,
    service_key: str | None = None,
    dependencies: tuple[str, ...] = (),
    required_runtime_tools: tuple[Literal["pixi"], ...] = (),
    driver: str = "marker",
    supported_systems: tuple[str, ...] = ("Windows", "Linux"),
    supported_architectures: tuple[str, ...] = (
        "AMD64",
        "x86_64",
        "arm64",
        "aarch64",
    ),
    supported_actions: tuple[str, ...] = (
        "install",
        "update",
        "repair",
        "remove",
        "start",
        "stop",
    ),
) -> ComponentDefinition:
    presentation = presentation_for(component_id)
    provider_metadata = provider_metadata_for(component_id)
    return ComponentDefinition(
        id=component_id,
        label=label,
        catalogue_role=provider_metadata.catalogue_role,
        replacement_component_id=provider_metadata.replacement_component_id,
        description=presentation.summary,
        guidance=presentation.guidance,
        section=presentation.section,
        display_order=presentation.order,
        languages=presentation.languages,
        capabilities=presentation.capabilities,
        models=presentation.models,
        install_options=presentation.install_options,
        driver=driver,
        supported_systems=supported_systems,
        supported_architectures=supported_architectures,
        compute_variants=compute,
        dependencies=dependencies,
        resource_locks=(f"component:{component_id}",),
        owned_paths=(path,),
        markers=markers,
        source_markers=source_markers,
        supported_actions=supported_actions,
        required_runtime_tools=required_runtime_tools,
        environment_owner=component_id,
        service_key=service_key,
        default_port=port,
        repo_url=repo_url,
        source_revision=source_revision,
        estimated_download_bytes=presentation.estimated_download_bytes,
        estimated_installed_bytes=presentation.estimated_installed_bytes,
        size_provenance=presentation.size_provenance,
        size_note=presentation.size_note,
    )


BUILTIN_COMPONENTS: tuple[ComponentDefinition, ...] = (
    _component(
        "pandrator",
        "Pandrator",
        path="app",
        markers=("Pandrator/pyproject.toml", "Pandrator/pandrator/web/cli.py"),
        source_markers=("pyproject.toml", "pandrator/web/cli.py"),
        compute=(ComputeVariant.CPU,),
        repo_url="https://github.com/lukaszliniewicz/Pandrator.git",
        required_runtime_tools=("pixi",),
    ),
    _component(
        "audio_cpp",
        "Local speech models (audio.cpp)",
        path="services/audio_cpp",
        markers=(),
        source_markers=("audiocpp_server", "tools/model_manager_v2.py", "server.json"),
        compute=(ComputeVariant.CPU, ComputeVariant.VULKAN, ComputeVariant.CUDA),
        port=AUDIO_CPP_PORT,
        service_key="tts.audio_cpp",
        driver="audio_cpp",
        supported_architectures=("AMD64", "amd64", "x86_64"),
    ),
    _component(
        "xtts",
        "XTTS v2",
        path="services/xtts",
        markers=("xtts2_api/run.py", "xtts2_api/pyproject.toml"),
        source_markers=("run.py", "pyproject.toml"),
        compute=(ComputeVariant.CPU, ComputeVariant.CUDA),
        repo_url="https://github.com/lukaszliniewicz/xtts2_api.git",
        source_revision="cbac060809581168dabfe99a947dc438556dc1f3",
        port=8020,
        service_key="tts.xtts",
        required_runtime_tools=("pixi",),
    ),
    _component(
        "voxcpm",
        "VoxCPM2",
        path="services/voxcpm",
        markers=("voxcpm_fastapi/run.py", "voxcpm_fastapi/pyproject.toml"),
        source_markers=("run.py", "pyproject.toml", "pandrator-manager-run.py"),
        compute=(ComputeVariant.CPU, ComputeVariant.CUDA),
        repo_url="https://github.com/lukaszliniewicz/voxcpm_fastapi.git",
        port=8021,
        service_key="tts.voxcpm",
        required_runtime_tools=("pixi",),
    ),
    _component(
        "fish_speech",
        "Fish S2 Pro",
        path="services/fish_speech",
        markers=("fishs2-cpp-fastapi/run.py", "fishs2-cpp-fastapi/pyproject.toml"),
        source_markers=("run.py", "pyproject.toml"),
        compute=(
            ComputeVariant.CPU,
            ComputeVariant.CUDA,
            ComputeVariant.VULKAN,
            ComputeVariant.METAL,
        ),
        repo_url="https://github.com/lukaszliniewicz/fishs2-cpp-fastapi.git",
        port=8022,
        service_key="tts.fish_speech",
        required_runtime_tools=("pixi",),
    ),
    _component(
        "voxtral",
        "Voxtral",
        path="services/voxtral",
        markers=("voxtral-fastapi",),
        source_markers=("run.sh",),
        compute=(ComputeVariant.WGPU,),
        repo_url="https://github.com/lukaszliniewicz/voxtral-fastapi.git",
        port=8000,
        service_key="tts.voxtral",
        required_runtime_tools=("pixi",),
    ),
    _component(
        "kokoro",
        "Kokoro",
        path="services/kokoro",
        markers=("Kokoro-FastAPI/api/src/main.py",),
        source_markers=(
            "api/src/main.py",
            ".pandrator-manager/pixi.toml",
            "pandrator-manager-run.py",
        ),
        compute=(
            ComputeVariant.CPU,
            ComputeVariant.CUDA,
            ComputeVariant.ROCM,
            ComputeVariant.METAL,
        ),
        repo_url="https://github.com/remsky/Kokoro-FastAPI.git",
        # v0.11.0, tried with the Manager's own installation steps.
        source_revision="38426e128e7cd3282ebd25e37bbe213304785256",
        port=8880,
        service_key="tts.kokoro",
        required_runtime_tools=("pixi",),
    ),
    _component(
        "silero",
        "Silero",
        path="services/silero",
        markers=("silero-fastapi/pyproject.toml", "silero-fastapi/pixi.lock"),
        source_markers=("pyproject.toml", "pixi.lock"),
        compute=(ComputeVariant.CPU,),
        repo_url="https://github.com/lukaszliniewicz/silero-fastapi.git",
        port=8001,
        service_key="tts.silero",
        required_runtime_tools=("pixi",),
    ),
    _component(
        "crispasr",
        "CrispASR",
        path="services/crispasr",
        markers=("CrispASR/install.json",),
        source_markers=("install.json",),
        compute=(
            ComputeVariant.CPU,
            ComputeVariant.CUDA,
            ComputeVariant.VULKAN,
            ComputeVariant.METAL,
        ),
        supported_actions=("install", "update", "repair", "remove"),
    ),
    _component(
        TEXT_RECOGNITION,
        "Text recognition",
        path=f"services/{TEXT_RECOGNITION}",
        markers=(),
        source_markers=(RECEIPT_NAME, WORKER_NAME),
        compute=(ComputeVariant.CPU,),
        required_runtime_tools=("pixi",),
        supported_architectures=("AMD64", "amd64", "x86_64"),
        supported_actions=("install", "update", "repair", "remove"),
    ),
    _component(
        "rvc",
        "RVC",
        path="services/rvc",
        markers=("rvc-python/run.py", "rvc-python/pyproject.toml"),
        source_markers=("run.py", "pyproject.toml"),
        compute=(ComputeVariant.CPU, ComputeVariant.CUDA),
        repo_url="https://github.com/lukaszliniewicz/rvc-python.git",
        port=8050,
        service_key="audio.rvc",
        required_runtime_tools=("pixi",),
    ),
    _component(
        "chatterbox",
        "Chatterbox",
        path="services/chatterbox",
        markers=("chatterbox-fastapi/run.py", "chatterbox-fastapi/pyproject.toml"),
        source_markers=("run.py", "pyproject.toml"),
        compute=(ComputeVariant.CPU, ComputeVariant.CUDA),
        repo_url="https://github.com/lukaszliniewicz/chatterbox-fastapi.git",
        port=8040,
        service_key="tts.chatterbox",
        required_runtime_tools=("pixi",),
    ),
    _component(
        "qwen_tts",
        "Qwen3 TTS",
        path="services/qwen_tts",
        markers=("kobold-qwen-fastapi/run.py", "kobold-qwen-fastapi/pyproject.toml"),
        source_markers=("run.py", "pyproject.toml"),
        compute=(
            ComputeVariant.CPU,
            ComputeVariant.CUDA,
            ComputeVariant.VULKAN,
            ComputeVariant.METAL,
        ),
        repo_url="https://github.com/lukaszliniewicz/kobold-qwen-fastapi.git",
        port=8042,
        service_key="tts.qwen",
        required_runtime_tools=("pixi",),
    ),
    _component(
        "magpie",
        "Magpie",
        path="services/magpie",
        markers=("magpie-fastapi/run.py", "magpie-fastapi/pyproject.toml"),
        source_markers=("run.py", "pyproject.toml"),
        compute=(ComputeVariant.CPU, ComputeVariant.CUDA),
        repo_url="https://github.com/lukaszliniewicz/magpie-fastapi.git",
        port=8030,
        service_key="tts.magpie",
        required_runtime_tools=("pixi",),
    ),
    _component(
        "xtts_finetuning",
        "XTTS fine-tuning",
        path="services/xtts_finetuning",
        markers=("easy_xtts_trainer/requirements.txt",),
        source_markers=("requirements.txt",),
        compute=(ComputeVariant.CPU, ComputeVariant.CUDA),
        repo_url="https://github.com/lukaszliniewicz/easy_xtts_trainer.git",
        dependencies=("xtts",),
        supported_actions=("remove",),
    ),
)


def builtin_registry() -> ComponentRegistry:
    return ComponentRegistry(
        definitions=BUILTIN_COMPONENTS,
        drivers=(MarkerComponentDriver(), AudioCppComponentDriver()),
    )
