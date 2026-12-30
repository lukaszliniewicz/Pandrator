"""Generation take publication inside a caller-owned transaction."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy import select, update
from sqlalchemy.orm import Session, defer

from ..artifacts.artifacts import ArtifactService, PreparedArtifactRegistration
from ..db.models import AudioTake, GenerationRun, GenerationSegment, UsageEvent, utcnow
from ..ownership.usage_identity import bind_usage_ownership


class MarkOutputAssembliesStaleProtocol(Protocol):
    def __call__(
        self,
        session: Session,
        session_id: str,
        *,
        generation_run_id: str | None = None,
        include_later_runs: bool = False,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class GenerationTakePublication:
    segment: GenerationSegment
    session_id: str
    run_id: str
    output_run_id: str
    # The run's recast controls revision, taken from the snapshot its job holds.
    recast_controls_revision: Any
    path: Path
    kind: str
    duration_ms: int
    parent_ids: list[str]
    parent_take_id: str | None
    settings: dict[str, Any]
    metadata: dict[str, Any]
    prepared: PreparedArtifactRegistration
    expected_selection: dict[str, Any] | None
    verification: dict[str, Any] | None


def publish_generation_take(
    session: Session,
    artifacts: ArtifactService,
    publication: GenerationTakePublication,
    *,
    usage_event_factory: Callable[[str], UsageEvent | None] | None,
    mark_stale: MarkOutputAssembliesStaleProtocol,
) -> None:
    """Publish one take without opening or committing a transaction."""
    segment = publication.segment
    segment_id = segment.id
    artifact = artifacts.register_in_session(
        session,
        publication.path,
        kind="audio",
        role="generation_take",
        session_id=publication.session_id,
        parent_ids=publication.parent_ids,
        settings=publication.settings,
        metadata=publication.metadata,
        _prepared=publication.prepared,
    )
    if usage_event_factory is not None:
        usage_event = usage_event_factory(artifact.id)
        if usage_event is not None:
            bind_usage_ownership(session, usage_event)
            session.add(usage_event)
    from ..plans.generation_edit_audio import selection_is_unchanged

    selected_before = session.scalar(
        select(AudioTake).where(
            AudioTake.generation_segment_id == segment_id,
            AudioTake.is_active.is_(True),
        )
    )
    expected_selection = publication.expected_selection
    activate_new = selection_is_unchanged(selected_before, expected_selection)
    # The job holds the snapshot and passes the one key this needs, because
    # reading one key in SQL still parses the whole 12 MB document (43 ms,
    # measured); the rest of the run row is all this transaction reads.
    run = session.get(
        GenerationRun,
        publication.run_id,
        options=[defer(GenerationRun.settings_snapshot_json, raiseload=True)],
    )
    controls_revision = publication.recast_controls_revision
    if controls_revision is not None:
        from ..cast.generation_controls import get_generation_controls

        activate_new = (
            activate_new
            and get_generation_controls(session, publication.session_id)["revision"]
            == controls_revision
        )
    if activate_new:
        deactivate = update(AudioTake).where(
            AudioTake.generation_segment_id == segment_id,
            AudioTake.is_active.is_(True),
        )
        session.execute(
            deactivate.values(
                is_active=False,
                revision=AudioTake.revision + 1,
            ).execution_options(synchronize_session=False)
        )
    new_take = AudioTake(
        generation_segment_id=segment_id,
        generation_run_id=publication.output_run_id,
        artifact_id=artifact.id,
        parent_take_id=publication.parent_take_id,
        kind=publication.kind,
        status="completed",
        settings_hash=artifact.settings_hash,
        duration_ms=publication.duration_ms,
        is_active=activate_new,
    )
    session.add(new_take)
    session.flush()
    from .generation_audio_versions import record_audio_version_take

    record_audio_version_take(session, publication.run_id, new_take, applied=activate_new)
    from ..plans.generation_edit_audio import publish_to_edit_copy

    publish_to_edit_copy(
        session,
        segment,
        new_take,
        artifact,
        expected_selection,
        allow_activation=activate_new if run is not None and run.audio_version_json else True,
    )
    segment.status = (
        "completed" if activate_new else (selected_before.status if selected_before else "ready")
    )
    if publication.verification is not None and publication.verification.get("status") != "passed":
        segment.marked = True
    segment.updated_at = utcnow()
    mark_stale(
        session,
        publication.session_id,
        generation_run_id=publication.output_run_id,
        include_later_runs=publication.output_run_id != publication.run_id,
    )
