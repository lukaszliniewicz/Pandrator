"""Carry an EPUB's title, author, language and cover with its source artifact."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from .artifacts import ArtifactService
from .models import Artifact, ArtifactEdge, SessionRecord

logger = logging.getLogger(__name__)


def prepare_epub_book_metadata(
    epub_path: str | Path, paths
) -> tuple[dict[str, Any], Path | None]:
    """Read the OPF and write a cover candidate before any write transaction.

    Anything wrong with the EPUB's metadata is logged in one line and gives no
    details; importing the book must never fail because of its cover.
    """
    from pandrator.logic.source_cleaning.epub_details import read_epub_details

    try:
        details = read_epub_details(str(epub_path))
    except Exception:
        logger.warning("Could not read the details of an EPUB.", exc_info=True)
        return {}, None
    cover_path: Path | None = None
    if details.cover is not None:
        target = paths.uploads / f"epub-cover-{uuid4().hex}{details.cover_suffix}"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(details.cover)
            cover_path = target
        except OSError:
            logger.warning("Could not keep the cover of an EPUB.", exc_info=True)
            target.unlink(missing_ok=True)
    metadata = {
        "title": details.title,
        "author": details.author,
        "language": details.language,
        "cover_artifact_id": "",
        "from": "the EPUB",
    }
    return metadata, cover_path


@contextmanager
def cover_kept_on_success(cover_path: Path | None) -> Iterator[None]:
    """Remove a prepared cover again unless the transaction inside is committed."""
    try:
        yield
    except BaseException:
        if cover_path is not None:
            cover_path.unlink(missing_ok=True)
        raise


def attach_prepared_epub_metadata(
    session,
    artifacts: ArtifactService,
    source_artifact: Artifact,
    metadata: dict[str, Any],
    cover_path: Path | None,
) -> None:
    """Register an already prepared cover and keep the metadata with the source."""
    cover_id = ""
    if cover_path is not None and cover_path.is_file():
        cover = artifacts.register_in_session(
            session,
            cover_path,
            kind="image",
            role="epub_cover",
            session_id=source_artifact.session_id,
            project_id=source_artifact.project_id,
            workspace_id=source_artifact.workspace_id,
            parent_ids=[source_artifact.id],
            metadata={
                "source_epub_artifact_id": source_artifact.id,
                "original_filename": cover_path.name,
            },
        )
        cover_id = cover.id
    source_artifact.metadata_json = {
        **(source_artifact.metadata_json or {}),
        "epub_metadata": {**metadata, "cover_artifact_id": cover_id},
    }


def book_metadata_for_session(session, session_id: str) -> dict[str, Any]:
    """Find the EPUB metadata belonging to the source the narration uses."""
    from .source_resolution import resolve_primary_source

    try:
        primary = resolve_primary_source(session, session_id)
    except (KeyError, ValueError, SQLAlchemyError):
        return {}
    current_id = primary.artifact.id if primary.artifact is not None else None
    # A bounded ancestor walk (at most four hops) keeps the number of reads
    # independent of how many artifacts the project has.
    for _hop in range(4):
        if not current_id:
            return {}
        artifact = session.get(Artifact, current_id)
        if artifact is None:
            return {}
        metadata = (artifact.metadata_json or {}).get("epub_metadata")
        if isinstance(metadata, dict):
            return metadata
        parent = session.scalar(
            select(ArtifactEdge.parent_artifact_id).where(
                ArtifactEdge.child_artifact_id == current_id
            )
        )
        current_id = parent
    return {}


def session_has_language(session, session_id: str) -> bool:
    """Whether the project already names a language of its own."""
    record = session.get(SessionRecord, session_id)
    if record is None:
        return False
    if str(record.source_language or "").strip().lower() not in {"", "auto"}:
        return True
    return bool(str(record.target_language or "").strip())
