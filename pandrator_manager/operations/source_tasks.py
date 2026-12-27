"""Stateless component source staging and shared task helpers."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

from dulwich import porcelain
from dulwich.objects import Tag
from dulwich.repo import Repo

from ..components.audiocpp import source_markers_for
from ..components.runtime_bootstrap import generated_runtime_files
from ..errors import ManagerError
from ..models import ComponentDefinition, TaskSpec
from ..tls import CABundleSelection, dulwich_config_with_ca
from .contracts import OperationTaskContext, UnsupportedTask
from .source_errors import _source_acquisition_error
from .task_files import _atomic_text

_COMMIT_ID = re.compile(r"[0-9a-f]{7,40}")


class ComponentSourceTasks:
    """Component source task methods without per-instance state."""

    @staticmethod
    def _source_acquisition_error(
        *,
        error: Exception,
        label: str,
        repo_url: str,
        ca_bundle: CABundleSelection,
    ) -> ManagerError:
        return _source_acquisition_error(
            error=error,
            label=label,
            repo_url=repo_url,
            ca_bundle=ca_bundle,
        )

    @staticmethod
    def _definition(
        execution: OperationTaskContext, task: TaskSpec
    ) -> ComponentDefinition:
        if not task.component_id:
            raise ValueError(f"Task {task.id} has no component owner.")
        return execution.registry.definition(task.component_id)

    def _staging_source(
        self,
        execution: OperationTaskContext,
        component_id: str,
    ) -> Path:
        target = execution.context.layout.staging / execution.operation.id / component_id / "source"
        return execution.context.layout.require_within(
            target,
            roots=(execution.context.layout.staging,),
        )

    def _execute_stage_component(
        self,
        execution: OperationTaskContext,
        task: TaskSpec,
    ) -> dict:
        execution.check_cancelled()
        definition = self._definition(execution, task)
        if not definition.repo_url:
            raise UnsupportedTask(
                f"{definition.label} has no signed or repository-backed "
                "installation source in this manager release."
            )
        release_tag = str(task.inputs.get("release_tag") or "") or None
        release_object = str(task.inputs.get("release_object") or "")
        release_version = str(task.inputs.get("release_version") or "")
        kept_revision = str(task.inputs.get("keep_installed_revision") or "") or None
        target = self._staging_source(execution, definition.id)
        if target.is_dir():
            self._prepare_runtime_adapter(target, definition.id)
        # A folder is reused only if it was cloned from this release. One left
        # by an earlier Manager may hold the newest state of the default branch.
        from_release = release_tag is None or self._head_object(target) == release_object
        if target.is_dir() and from_release and self._markers_present(
            target,
            definition.source_markers,
        ):
            self._ensure_source_revision(target, definition)
            self._check_kept_revision(target, definition, kept_revision, release_version)
            return {
                "staged_path": str(target),
                "revision": self._revision(target),
                "reused": True,
            }
        if target.exists():
            execution.context.layout.require_within(
                target,
                roots=(execution.context.layout.staging,),
            )
            shutil.rmtree(target)
        # A clone is made beside its final name and renamed once it is complete,
        # so a download cut off half way is never reused as a finished source.
        partial = target.with_name(f"{target.name}.partial")
        if partial.exists():
            execution.context.layout.require_within(
                partial,
                roots=(execution.context.layout.staging,),
            )
            shutil.rmtree(partial)
        target.parent.mkdir(parents=True, exist_ok=True)
        git_config, ca_bundle = dulwich_config_with_ca(execution.context.environment)
        try:
            cloned = porcelain.clone(
                definition.repo_url,
                str(partial),
                checkout=True,
                config=git_config,
                # A release tag needs only its own commit, not the history.
                depth=1 if release_tag else None,
                branch=release_tag,
            )
        except Exception as error:
            raise self._source_acquisition_error(
                error=error,
                label=definition.label,
                repo_url=definition.repo_url,
                ca_bundle=ca_bundle,
            ) from error
        # Dulwich can retain pack files on Windows. Close before the
        # path-based revision reset so a failed checkout cannot leak handles.
        try:
            cloned.close()
        except Exception as error:
            raise RuntimeError(
                f"{definition.label} source repository could not be closed."
            ) from error
        if definition.source_revision:
            self._ensure_source_revision(partial, definition)
        try:
            self._check_kept_revision(partial, definition, kept_revision, release_version)
        except ManagerError:
            shutil.rmtree(partial, ignore_errors=True)
            raise
        partial.rename(target)
        self._prepare_runtime_adapter(target, definition.id)
        execution.check_cancelled()
        return {
            "staged_path": str(target),
            "revision": self._revision(target),
            "reused": False,
        }

    @staticmethod
    def _prepare_runtime_adapter(target: Path, component_id: str) -> None:
        for relative, content in generated_runtime_files(component_id).items():
            _atomic_text(target / relative, content)

    @classmethod
    def _ensure_source_revision(
        cls, target: Path, definition: ComponentDefinition
    ) -> None:
        """Ensure a reusable Git source tree is at its requested revision."""

        requested = definition.source_revision
        if not requested:
            return
        if cls._revision(target).casefold().startswith(requested.casefold()):
            return
        try:
            porcelain.reset(
                str(target),
                mode="hard",
                treeish=requested,
            )
        except Exception as error:
            raise RuntimeError(
                f"{definition.label} source revision {requested} could not be checked out."
            ) from error
        selected = cls._revision(target)
        if not selected.casefold().startswith(requested.casefold()):
            raise RuntimeError(
                f"{definition.label} source revision {requested} was not "
                f"checked out (selected {selected})."
            )

    @staticmethod
    def _source_markers(
        execution: OperationTaskContext, definition: ComponentDefinition
    ) -> tuple[str, ...]:
        if definition.id == "audio_cpp":
            return source_markers_for(execution.context.system)
        return definition.source_markers

    @staticmethod
    def _revision(repository: Path) -> str:
        try:
            with Repo(str(repository)) as selected:
                revision = selected.head()
                named = selected[revision]
                # An annotated tag leaves its own object in HEAD; the slot is
                # named for the commit it points at.
                if isinstance(named, Tag):
                    revision = named.object[1]
                return revision.decode("ascii")
        except Exception:
            return "unversioned"

    @staticmethod
    def _head_object(repository: Path) -> str:
        try:
            with Repo(str(repository)) as selected:
                return selected.head().decode("ascii")
        except Exception:
            return "unversioned"

    @classmethod
    def _check_kept_revision(
        cls,
        target: Path,
        definition: ComponentDefinition,
        kept: str | None,
        release_version: str,
    ) -> None:
        """Refuse a repair whose release is not the commit that is installed.

        Repair must not put an older release in place of an installed commit
        that is not in it: the database may already be at a newer revision.
        """

        if not kept or not _COMMIT_ID.fullmatch(kept.casefold()):
            return
        revision = cls._revision(target)
        if revision.casefold().startswith(kept.casefold()) or kept.casefold().startswith(
            revision.casefold()
        ):
            return
        raise ManagerError(
            "installed_not_released",
            f"{definition.label} is installed from commit {kept[:12]}, which is not "
            f"the released version {release_version} (commit {revision[:12]}). Repair "
            "keeps the installed copy and does not replace it with that release. "
            "Update to the newest release instead.",
            {
                "installed_revision": kept,
                "release_version": release_version,
                "release_revision": revision,
            },
            409,
        )

    @staticmethod
    def _markers_present(root: Path, markers: tuple[str, ...]) -> bool:
        return bool(markers) and all((root / marker).exists() for marker in markers)

    def _stage_result(
        self,
        execution: OperationTaskContext,
        component_id: str,
    ) -> dict:
        key = f"{component_id}:stage"
        try:
            return execution.prior_results[key]
        except KeyError:
            raise RuntimeError(f"Missing staged result for {component_id}.") from None
