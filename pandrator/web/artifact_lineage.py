"""Ancestry walks shared by fork validation and dispatch admission."""

from __future__ import annotations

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


def _walk(session: Session, starts: Iterable[str]) -> tuple[str, int | None] | None:
    pending = [str(value) for value in starts if value]
    seen: set[str] = set()
    while pending and len(seen) < 64:
        current_id = pending.pop(0)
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
        parents = list(
            session.scalars(
                select(ArtifactEdge.parent_artifact_id).where(
                    ArtifactEdge.child_artifact_id == current.id
                )
            ).all()
        )
        for key in _METADATA_PARENTS:
            value = metadata.get(key)
            if isinstance(value, str) and value:
                parents.append(value)
        parents.extend(_generation_source_artifact_ids(session, current))
        pending.extend(parent for parent in parents if parent not in seen)
    return None


def translation_lineage(session: Session, artifact_id: str) -> tuple[str, int | None] | None:
    """Return ``(artifact_id, revision_number)`` of the source translation.

    Walks artifact parents (edges, then the metadata pointers derived
    subtitle artifacts carry) until a translation artifact is found. A stamped
    output returns its recorded translation directly. Generation takes and
    assemblies without an edge to their input fall back to the generation plan
    revision's recorded source artifact. The revision number is that
    artifact's document revision number, when it has a materialized revision.
    """
    return _walk(session, [str(artifact_id)])


def translation_lineage_metadata(
    session: Session, artifact_ids: Iterable[str]
) -> dict[str, Any]:
    """The two lineage fields for outputs made from these parents or inputs."""
    lineage = _walk(session, artifact_ids)
    if lineage is None:
        return {}
    return {
        "source_translation_artifact_id": lineage[0],
        "source_translation_revision": lineage[1],
    }
