"""Signed release task execution and rollback without per-instance state."""

from __future__ import annotations

import shutil

from ..artifacts import ArtifactDownloader, ArtifactSpec, SafeExtractor
from ..errors import ManagerError
from ..legacy_data import (
    legacy_data_inventory,
    reconcile_legacy_data,
    rollback_legacy_data,
)
from ..models import PreflightCheck, TaskSpec
from ..preflight import HostPreflight
from ..releases.authority import ReleaseAuthority
from ..releases.bundles import release_cache_path, validate_release_bundle
from ..releases.handoff import (
    prepare_manager_handoff,
    rollback_prepared_manager_handoff,
)
from ..releases.models import ReleaseArtifact
from ..sizes import _arrived_size
from .contracts import OperationTaskContext, UnsupportedTask


class ReleaseTasks:
    """Stateless signed-release task methods used by the filesystem handler."""

    @staticmethod
    def _authority(execution: OperationTaskContext) -> ReleaseAuthority:
        if execution.release_authority is None:
            raise UnsupportedTask(
                "Signed release operations are unavailable in this manager process."
            )
        return execution.release_authority

    @staticmethod
    def _release_artifact(value: object) -> ReleaseArtifact:
        try:
            return ReleaseArtifact.model_validate(value)
        except Exception as error:
            raise ManagerError(
                "invalid_release_operation",
                "The persisted release artifact contract is invalid.",
                {"reason": str(error)},
                500,
            ) from error

    @staticmethod
    def _prior(
        execution: OperationTaskContext,
        task_id: str,
    ) -> dict:
        try:
            return execution.prior_results[task_id]
        except KeyError:
            raise RuntimeError(f"Missing successful prerequisite result: {task_id}") from None

    def _execute_verify_release(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> dict:
        execution.check_cancelled()
        manifest_value = task.inputs.get("manifest")
        if not isinstance(manifest_value, dict):
            raise ManagerError(
                "invalid_release_operation",
                "The persisted release operation has no signed manifest.",
                http_status=500,
            )
        release = self._authority(execution).verify(manifest_value)
        planned_artifact = self._release_artifact(task.inputs.get("artifact"))
        if planned_artifact.model_dump(mode="json") != release.artifact.model_dump(mode="json"):
            raise ManagerError(
                "release_plan_changed",
                "The host artifact selected during execution differs from "
                "the reviewed release plan.",
                http_status=409,
            )
        checks = list(
            HostPreflight(
                execution.context,
                execution.registry,
            ).evaluate(
                desired={},
                tasks=execution.plan.tasks,
            )
        )
        if bool(task.inputs.get("offline")):
            spec = ArtifactSpec(
                url=release.artifact.url,
                sha256=release.artifact.sha256,
                size_bytes=release.artifact.size_bytes,
                filename=release.artifact.filename,
            )
            cached = release_cache_path(
                execution.context.layout,
                release.artifact,
            )
            available = ArtifactDownloader.matches(cached, spec)
            checks.append(
                PreflightCheck(
                    code="release.offline_cache",
                    status="pass" if available else "error",
                    message=(
                        "The exact signed artifact is available in the local cache."
                        if available
                        else "Offline release activation requires the exact "
                        "signed artifact in the local cache."
                    ),
                    details={"path": str(cached)},
                )
            )
        selected_checks = tuple(checks)
        HostPreflight.require_success(selected_checks)
        return {
            "product": release.manifest.payload.product,
            "channel": release.manifest.payload.channel,
            "version": release.manifest.payload.version,
            "sequence": release.manifest.payload.sequence,
            "manifest_digest": release.manifest.digest,
            "verified_key_ids": list(release.manifest.verified_key_ids),
            "artifact": release.artifact.model_dump(mode="json"),
            "checks": [check.model_dump(mode="json") for check in selected_checks],
        }

    def _execute_download_release(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> dict:
        execution.check_cancelled()
        artifact = self._release_artifact(task.inputs.get("artifact"))
        specification = ArtifactSpec(
            url=artifact.url,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            filename=artifact.filename,
        )
        destination = release_cache_path(
            execution.context.layout,
            artifact,
        )

        def progress(written: int, declared: int | None) -> None:
            whole = declared or artifact.size_bytes
            fraction = min(written / whole, 1.0) if whole else None
            execution.report_progress(
                fraction,
                f"{task.label}: {_arrived_size(written, whole)}",
            )

        selected = ArtifactDownloader(
            cancellation=execution.cancellation,
            environment=execution.context.environment,
            on_progress=progress,
        ).download_with_result(
            specification,
            destination,
            offline=bool(task.inputs.get("offline")),
        )
        return {
            "artifact_path": str(selected.path),
            "artifact": artifact.model_dump(mode="json"),
            "cache_reused": selected.cache_reused,
        }

    def _execute_stage_release(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> dict:
        execution.check_cancelled()
        artifact = self._release_artifact(task.inputs.get("artifact"))
        download = self._prior(execution, "release:download")
        source = execution.context.layout.require_within(
            str(download.get("artifact_path") or ""),
            roots=(execution.context.layout.cache,),
        )
        specification = ArtifactSpec(
            url=artifact.url,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            filename=artifact.filename,
        )
        if not ArtifactDownloader.matches(source, specification):
            raise ManagerError(
                "release_cache_corrupt",
                "The cached release artifact no longer matches its signed digest.",
                {"path": str(source)},
                409,
            )
        product = str(task.inputs.get("product") or "")
        version = str(task.inputs.get("version") or "")
        target = execution.context.layout.staging / execution.operation.id / "release" / "bundle"
        target = execution.context.layout.require_within(
            target,
            roots=(execution.context.layout.staging,),
        )
        if target.is_dir():
            try:
                validated = validate_release_bundle(
                    target,
                    product=product,
                    version=version,
                )
            except ManagerError:
                shutil.rmtree(target)
            else:
                return {
                    "staged_path": str(validated.root),
                    "application_root": str(validated.application_root),
                    "python": str(validated.python),
                    "bundle": validated.metadata.model_dump(mode="json"),
                    "reused": True,
                }
        target.parent.mkdir(parents=True, exist_ok=True)
        SafeExtractor().extract(source, target)
        execution.check_cancelled()
        validated = validate_release_bundle(
            target,
            product=product,
            version=version,
        )
        return {
            "staged_path": str(validated.root),
            "application_root": str(validated.application_root),
            "python": str(validated.python),
            "bundle": validated.metadata.model_dump(mode="json"),
            "reused": False,
        }

    def _execute_reconcile_legacy_data(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> dict:
        execution.check_cancelled()
        inventory = legacy_data_inventory(execution.context.layout)
        reviewed = task.inputs.get("inventory")
        if not isinstance(reviewed, dict) or inventory.as_dict() != reviewed:
            raise ManagerError(
                "legacy_data_changed",
                "Legacy data changed after the operation plan was reviewed.",
                {
                    "reviewed": reviewed if isinstance(reviewed, dict) else {},
                    "current": inventory.as_dict(),
                },
                409,
            )
        result = reconcile_legacy_data(
            execution.context.layout,
            inventory=inventory,
        )
        execution.check_cancelled()
        return result

    def _rollback_reconcile_legacy_data(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
        result: dict,
    ) -> None:
        del task
        rollback_legacy_data(execution.context.layout, result)

    def _execute_prepare_manager_handoff(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> dict:
        manifest_value = task.inputs.get("manifest")
        if not isinstance(manifest_value, dict):
            raise ManagerError(
                "invalid_release_operation",
                "The persisted manager release has no signed manifest.",
                http_status=500,
            )
        release = self._authority(execution).verify(
            manifest_value,
            expected_product="pandrator-manager",
        )
        artifact = self._release_artifact(task.inputs.get("artifact"))
        if artifact.model_dump(mode="json") != release.artifact.model_dump(mode="json"):
            raise ManagerError(
                "release_plan_changed",
                "The manager handoff artifact differs from the reviewed plan.",
                http_status=409,
            )
        stage = self._prior(execution, "release:stage")
        staged = execution.context.layout.require_within(
            str(stage.get("staged_path") or ""),
            roots=(execution.context.layout.staging,),
        )
        return prepare_manager_handoff(
            layout=execution.context.layout,
            store=execution.store,
            operation_id=execution.operation.id,
            expected_revision=execution.plan.expected_revision,
            release=release,
            staged_directory=staged,
        )

    def _rollback_prepare_manager_handoff(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
        result: dict,
    ) -> None:
        del task
        rollback_prepared_manager_handoff(
            layout=execution.context.layout,
            operation_id=execution.operation.id,
            result=result,
        )
