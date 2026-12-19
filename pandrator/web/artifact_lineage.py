"""Ancestry walks shared by fork validation and dispatch admission."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import (
    Artifact,
    ArtifactEdge,
    DocumentRevision,
    GenerationPlanRevision,
    GenerationRun,
    OutputAssembly,
)


def artifact_ancestor_ids(session: Session, artifact_id: str) -> set[str]:
    """Return the artifact and every artifact it descends from.

    Ancestry follows registered parent edges and the ``source_artifact_id``
    recorded in an artifact's metadata. The walk is iterative and visits each
    artifact once, so a cycle cannot keep it running.
    """

    ancestors: set[str] = set()
    frontier = [str(artifact_id)]
    while frontier:
        child_id = frontier.pop()
        if child_id in ancestors:
            continue
        ancestors.add(child_id)
        frontier.extend(
            session.scalars(
                select(ArtifactEdge.parent_artifact_id).where(
                    ArtifactEdge.child_artifact_id == child_id
                )
            ).all()
        )
        item = session.get(Artifact, child_id)
        source_id = (item.metadata_json or {}).get("source_artifact_id") if item else None
        if source_id:
            frontier.append(str(source_id))
    return ancestors


# Metadata pointers some derived artifacts carry instead of (or besides) an
# edge to their parent.
_METADATA_PARENTS = ("source_artifact_id", "original_parent_id")


def _artifact_revision_number(session: Session, artifact: Artifact) -> int | None:
    revision_id = str((artifact.metadata_json or {}).get("revision_id") or "")
    revision = session.get(DocumentRevision, revision_id) if revision_id else None
    return revision.revision_number if revision is not None else None


def _plan_source_artifact_id(session: Session, plan_revision_id: str | None) -> str | None:
    if not plan_revision_id:
        return None
    revision = session.get(GenerationPlanRevision, plan_revision_id)
    if revision is None:
        return None
    source_id = (revision.settings_json or {}).get("_source_artifact_id")
    return str(source_id) if isinstance(source_id, str) and source_id else None


def plan_source_artifact_id(session: Session, plan_revision_id: str | None) -> str | None:
    """The source artifact recorded by one speech plan revision."""

    return _plan_source_artifact_id(session, plan_revision_id)


def _generation_source_artifact_ids(session: Session, artifact: Artifact) -> list[str]:
    """Source artifacts recorded by generation provenance (takes, assemblies)."""
    metadata = artifact.metadata_json or {}
    plan_revision_ids: list[str] = []
    run_id = metadata.get("generation_run_id")
    if isinstance(run_id, str) and run_id:
        run = session.get(GenerationRun, run_id)
        if run is not None and run.plan_revision_id:
            plan_revision_ids.append(str(run.plan_revision_id))
    assembly_id = metadata.get("output_assembly_id")
    if isinstance(assembly_id, str) and assembly_id:
        assembly = session.get(OutputAssembly, assembly_id)
        if assembly is not None:
            settings = (
                assembly.settings_json if isinstance(assembly.settings_json, dict) else {}
            )
            plan_id = settings.get("plan_revision_id")
            if isinstance(plan_id, str) and plan_id:
                plan_revision_ids.append(plan_id)
            if assembly.generation_run_id:
                run = session.get(GenerationRun, assembly.generation_run_id)
                if run is not None and run.plan_revision_id:
                    plan_revision_ids.append(str(run.plan_revision_id))
    sources = [
        source_id
        for plan_id in dict.fromkeys(plan_revision_ids)
        if (source_id := _plan_source_artifact_id(session, plan_id)) is not None
    ]
    return sources


def _plan_lineage(session: Session, plan_revision_id: str | None) -> tuple[str, int | None] | None:
    """The recorded source artifact of one plan revision, if it still exists."""
    source_id = _plan_source_artifact_id(session, plan_revision_id)
    if source_id is None:
        return None
    source = session.get(Artifact, source_id)
    if source is None or source.state == "deleted" or source.role != "translation":
        return None
    return source.id, _artifact_revision_number(session, source)


def _walk(session: Session, starts: Iterable[str]) -> tuple[str, int | None] | None:
    pending = deque(str(value) for value in starts if value)
    seen: set[str] = set()
    while pending:
        current_id = pending.popleft()
        if current_id in seen:
            continue
        seen.add(current_id)
        current = session.get(Artifact, current_id)
        if current is None:
            continue
        if current.role == "translation":
            return current.id, _artifact_revision_number(session, current)
        metadata = current.metadata_json or {}
        stamped_id = metadata.get("source_translation_artifact_id")
        if "source_translation_artifact_id" in metadata and stamped_id is None:
            # Stamped with no translation: this output's lineage was decided
            # when it was made (a dub whose speech has none, say), so its
            # parents, such as the recording under a dub, must not decide it.
            continue
        if isinstance(stamped_id, str) and stamped_id:
            stamped_revision = metadata.get("source_translation_revision")
            if isinstance(stamped_revision, bool) or not isinstance(stamped_revision, int):
                target = session.get(Artifact, stamped_id)
                stamped_revision = (
                    _artifact_revision_number(session, target)
                    if target is not None
                    else None
                )
            return stamped_id, stamped_revision
        assembly_id = metadata.get("output_assembly_id")
        if isinstance(assembly_id, str) and assembly_id:
            assembly = session.get(OutputAssembly, assembly_id)
            if assembly is not None and isinstance(assembly.settings_json, dict):
                plan_id = assembly.settings_json.get("plan_revision_id")
                if isinstance(plan_id, str) and plan_id:
                    lineage = _plan_lineage(session, plan_id)
                    if lineage is not None:
                        return lineage
        generation_sources = _generation_source_artifact_ids(session, current)
        for source_id in generation_sources:
            lineage = _plan_lineage_for_source(session, source_id)
            if lineage is not None:
                return lineage
        parents = list(generation_sources)
        for key in _METADATA_PARENTS:
            value = metadata.get(key)
            if isinstance(value, str) and value:
                parents.append(value)
        parents.extend(
            session.scalars(
                select(ArtifactEdge.parent_artifact_id).where(
                    ArtifactEdge.child_artifact_id == current.id
                )
            ).all()
        )
        pending.extend(parent for parent in parents if parent not in seen)
    return None


def _plan_lineage_for_source(
    session: Session, source_id: str
) -> tuple[str, int | None] | None:
    source = session.get(Artifact, source_id)
    if source is None or source.state == "deleted":
        return None
    if source.role == "translation":
        return source.id, _artifact_revision_number(session, source)
    return None


def translation_lineage(session: Session, artifact_id: str) -> tuple[str, int | None] | None:
    """Return ``(artifact_id, revision_number)`` of the source translation.

    An assembly is resolved from its output assembly's plan revision source
    artifact first. Otherwise walks generation provenance before artifact
    parents (edges and the metadata pointers derived subtitle artifacts
    carry) until a translation artifact is found. A stamped output returns its
    recorded translation directly, and one stamped with none ends its branch. The revision number is that artifact's
    document revision number, when it has a materialized revision.
    """
    return _walk(session, [str(artifact_id)])


def translation_lineage_metadata(
    session: Session,
    artifact_ids: Iterable[str],
    *,
    plan_revision_id: str | None = None,
    captured_translation: tuple[str, int | None] | None = None,
) -> dict[str, Any]:
    """The two lineage fields for outputs made from these parents or inputs.

    An output made under a plan revision (an assembly) takes its lineage from
    the plan's source artifact alone, or none. Its takes are not walked, so an
    inherited take cannot decide it and the cost does not grow with segments.
    A refresh whose reviewed plan is compatible with a different captured
    translation passes that translation explicitly instead.
    """
    if captured_translation is not None:
        return {
            "source_translation_artifact_id": captured_translation[0],
            "source_translation_revision": captured_translation[1],
        }
    if plan_revision_id:
        source_id = _plan_source_artifact_id(session, plan_revision_id)
        source = session.get(Artifact, source_id) if source_id else None
        lineage = (
            _walk(session, [source.id])
            if source is not None and source.state != "deleted"
            else None
        )
    else:
        lineage = _walk(session, artifact_ids)
    if lineage is None:
        # Recorded as none, so a later walk from this output or anything made
        # from it stops here instead of reaching parents that do not decide it.
        return {
            "source_translation_artifact_id": None,
            "source_translation_revision": None,
        }
    return {
        "source_translation_artifact_id": lineage[0],
        "source_translation_revision": lineage[1],
    }
