"""Reusable source assets, session attachments and source lifecycle operations."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

from sqlalchemy import case, exists, func, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from ..access.contracts import ProjectAction
from ..access.current_session_policy import require_current_session_access
from ..access.source_library_policy import (
    require_source_artifact_publication_access,
    require_source_asset_access,
    require_source_library_workspace,
    source_reference_visibility_clause,
)
from ..accounts.execution_actor import UserActor, current_execution_actor
from ..artifacts.artifact_selection import select_source_path
from ..artifacts.source_resolution import classify_source, resolve_media_source
from ..db.batches import in_batches
from ..db.database import Database
from ..db.models import (
    Artifact,
    SessionRecord,
    SessionSetting,
    SessionSource,
    SourceAsset,
    utcnow,
)
from ..projects.source_identity import source_creation_workspace, validate_source_attachment
from ..settings.settings_policy import RevisionConflict
from ..settings.trash_policy import deleted_after

# Which recording was kept by itself when captions became the source.
_KEPT_RECORDING = "_kept_recording"


class SourceLibraryService:
    def __init__(self, database: Database, artifacts=None):
        self.database = database
        self.artifacts = artifacts

    def _managed_source_path(self, relative_path: str | None) -> str | None:
        if not relative_path or self.artifacts is None:
            return None
        try:
            return str(self.artifacts.paths.managed_path(relative_path))
        except (OSError, ValueError):
            # Invalid legacy paths must not break the entire Sources tab.
            return None

    @staticmethod
    def _asset_payload(
        asset: SourceAsset,
        *,
        managed_path: str | None = None,
        reference_count: int = 0,
        current_reference_count: int = 0,
    ) -> dict[str, Any]:
        return {
            "id": asset.id,
            "workspace_id": asset.workspace_id,
            "artifact_id": asset.artifact_id,
            "display_name": asset.display_name,
            "kind": asset.kind,
            "mime_type": asset.mime_type,
            "external_path": asset.external_path,
            "path": managed_path,
            "size_bytes": asset.size_bytes,
            "content_hash": asset.content_hash,
            "state": asset.state,
            "metadata": asset.metadata_json,
            "purge_after": (asset.metadata_json or {}).get("purge_after"),
            "revision": asset.revision,
            "reference_count": reference_count,
            "current_reference_count": current_reference_count,
            "created_at": asset.created_at.isoformat(),
            "updated_at": asset.updated_at.isoformat(),
        }

    def ensure_for_artifact(
        self,
        artifact_id: str,
        *,
        display_name: str | None = None,
        kind: str | None = None,
        workspace_id: str | None = None,
    ) -> SourceAsset:
        with self.database.immediate_session() as session:
            asset = self.ensure_for_artifact_in_session(
                session,
                artifact_id,
                display_name=display_name,
                kind=kind,
                workspace_id=workspace_id,
            )
            session.expunge(asset)
            return asset

    @staticmethod
    def ensure_for_artifact_in_session(
        session: Session,
        artifact_id: str,
        *,
        display_name: str | None = None,
        kind: str | None = None,
        workspace_id: str | None = None,
    ) -> SourceAsset:
        require_source_artifact_publication_access(session, artifact_id)
        artifact = session.get(Artifact, artifact_id)
        if artifact is None:
            raise KeyError(artifact_id)
        workspace = source_creation_workspace(session, artifact, workspace_id=workspace_id)
        asset = session.scalar(select(SourceAsset).where(SourceAsset.artifact_id == artifact_id))
        if asset is None:
            name = display_name or str(
                (artifact.metadata_json or {}).get("original_filename")
                or Path(artifact.relative_path).name
            )
            asset = SourceAsset(
                workspace_id=workspace.id,
                artifact_id=artifact.id,
                display_name=name,
                kind=kind or Path(name).suffix.lower().lstrip(".") or artifact.kind,
                mime_type=artifact.mime_type,
                size_bytes=artifact.size_bytes,
                content_hash=artifact.content_hash,
                metadata_json={"legacy_session_id": artifact.session_id}
                if artifact.session_id
                else {},
            )
            session.add(asset)
            session.flush()
        return asset

    def attach(
        self,
        session_id: str,
        source_asset_id: str,
        *,
        role: str = "primary",
        expected_session_revision: int | None = None,
        db_session: Session | None = None,
    ) -> dict[str, Any]:
        if db_session is not None:
            return self.attach_in_session(
                db_session,
                session_id,
                source_asset_id,
                role=role,
                expected_session_revision=(expected_session_revision),
            )
        with self.database.immediate_session() as session:
            return self.attach_in_session(
                session,
                session_id,
                source_asset_id,
                role=role,
                expected_session_revision=(expected_session_revision),
            )

    @staticmethod
    def _retire(attachments: Iterable[SessionSource]) -> None:
        for current in attachments:
            current.is_current = False
            current.revision += 1
            current.updated_at = utcnow()

    @classmethod
    def _make_current(
        cls, session: Session, session_id: str, source_asset_id: str, role: str
    ) -> SessionSource:
        cls._retire(
            session.scalars(
                select(SessionSource).where(
                    SessionSource.session_id == session_id,
                    SessionSource.role == role,
                    SessionSource.is_current.is_(True),
                )
            ).all()
        )
        attachment = session.scalar(
            select(SessionSource).where(
                SessionSource.session_id == session_id,
                SessionSource.source_asset_id == source_asset_id,
                SessionSource.role == role,
            )
        )
        if attachment is None:
            attachment = SessionSource(
                session_id=session_id, source_asset_id=source_asset_id, role=role
            )
            session.add(attachment)
        else:
            attachment.is_current = True
            attachment.revision += 1
            attachment.updated_at = utcnow()
        return attachment

    @classmethod
    def _settle_recording(cls, session: Session, session_id: str, asset: SourceAsset) -> None:
        """Keep the recording of a project that gets captions for it.

        The captions become the source of the text. The recording stays what it was,
        so nothing made from it is out of date. Another recording as the source takes
        the place of one that was kept this way.
        """
        arriving = classify_source(
            name=asset.display_name, kind=asset.kind, mime_type=asset.mime_type or ""
        )
        if arriving == "subtitles":
            recording = resolve_media_source(session, session_id)
            if (
                recording.has_audio
                and recording.source_asset is not None
                and recording.attachment is not None
                and recording.attachment.role == "primary"
            ):
                kept = cls._make_current(session, session_id, recording.source_asset.id, "media")
                session.flush()
                # A choice made later changes the revision and so stays a choice.
                mark = session.get(SessionSetting, (session_id, _KEPT_RECORDING))
                if mark is None:
                    mark = SessionSetting(
                        session_id=session_id, section=_KEPT_RECORDING, value_json={}
                    )
                    session.add(mark)
                mark.value_json = {"attachment_id": kept.id, "revision": kept.revision}
        elif arriving in {"audio", "video"}:
            mark = session.get(SessionSetting, (session_id, _KEPT_RECORDING))
            if mark is None:
                return
            kept = session.get(SessionSource, mark.value_json.get("attachment_id"))
            session.delete(mark)
            if (
                kept is None
                or not kept.is_current
                or kept.revision != mark.value_json.get("revision")
            ):
                return
            previous = resolve_media_source(session, session_id).artifact
            if previous is not None and previous.id != asset.artifact_id:
                cls._change_recording(session, session_id, previous.id, asset.artifact_id)
            cls._retire([kept])

    @staticmethod
    def _change_recording(
        session: Session, session_id: str, previous_id: str | None, artifact_id: str | None
    ) -> None:
        """What depends on the timing of the former recording no longer holds."""
        from .source_management import _invalidate_recording_outputs, assert_session_idle

        assert_session_idle(session, session_id)
        _invalidate_recording_outputs(session, session_id, previous_id)
        timing = session.get(SessionSetting, (session_id, "_recording_timing_review"))
        if timing is None:
            timing = SessionSetting(
                session_id=session_id, section="_recording_timing_review", value_json={}
            )
            session.add(timing)
        timing.value_json = {
            "required": bool(previous_id or (timing.value_json or {}).get("required")),
            "media_artifact_id": artifact_id,
        }
        timing.revision = (timing.revision or 0) + 1

    def attach_in_session(
        self,
        session: Session,
        session_id: str,
        source_asset_id: str,
        *,
        role: str = "primary",
        expected_session_revision: int | None = None,
    ) -> dict[str, Any]:
        require_current_session_access(session, session_id, ProjectAction.EDIT)
        require_source_asset_access(session, source_asset_id, project_session_id=session_id)
        session_record = session.get(SessionRecord, session_id)
        asset = session.get(SourceAsset, source_asset_id)
        if session_record is None or asset is None:
            raise KeyError(session_id)
        validate_source_attachment(session, session_id, asset)
        if asset.state == "trashed":
            raise ValueError("Restore this source before attaching it to a session.")
        if (
            expected_session_revision is not None
            and session_record.revision != expected_session_revision
        ):
            raise RevisionConflict("The session changed before its source was attached.")
        if role == "media" and classify_source(
            name=asset.display_name, kind=asset.kind, mime_type=asset.mime_type or ""
        ) not in {"audio", "video"}:
            raise ValueError("A media target must be an audio or video source, not subtitle text.")
        if role == "media":
            from .source_management import assert_session_idle

            assert_session_idle(session, session_id)
            previous_media = resolve_media_source(session, session_id)
            previous_id = (
                previous_media.artifact.id
                if previous_media.artifact and previous_media.has_audio
                else None
            )
            if previous_id != asset.artifact_id:
                self._change_recording(session, session_id, previous_id, asset.artifact_id)
        if role == "primary":
            self._settle_recording(session, session_id, asset)
        attachment = self._make_current(session, session_id, source_asset_id, role)
        subtitle_revision = None
        if role == "primary":
            if self.artifacts is not None and str(asset.kind).lower() in {"srt", "vtt"}:
                from ..subtitles.subtitle_sources import adopt_subtitle_source_in_session

                if asset.artifact_id is None:
                    raise KeyError(asset.artifact_id)
                subtitle_revision = adopt_subtitle_source_in_session(
                    session, self.artifacts, session_id, asset.artifact_id
                )
            select_source_path(session, session_id, asset.artifact_id)
        if expected_session_revision is not None:
            session_record.revision += 1
            session_record.updated_at = utcnow()
        session.flush()
        return {
            "id": attachment.id,
            "session_id": session_id,
            "source_asset_id": source_asset_id,
            "subtitle_revision": subtitle_revision,
            "role": role,
            "is_current": True,
            "revision": attachment.revision,
            "session_revision": session_record.revision,
        }

    def adopt_subtitles(
        self, session_id: str, source_asset_id: str, *, expected_session_revision: int | None = None
    ) -> dict[str, Any]:
        """Recover an attached subtitle source without another upload."""
        from ..subtitles.subtitle_sources import adopt_subtitle_source_in_session

        if self.artifacts is None:
            raise ValueError("Subtitle adoption requires the managed artifact service.")
        with self.database.immediate_session() as session:
            require_current_session_access(session, session_id, ProjectAction.EDIT)
            require_source_asset_access(session, source_asset_id, project_session_id=session_id)
            record = session.get(SessionRecord, session_id)
            asset = session.get(SourceAsset, source_asset_id)
            attachment = session.scalar(
                select(SessionSource).where(
                    SessionSource.session_id == session_id,
                    SessionSource.source_asset_id == source_asset_id,
                    SessionSource.role == "primary",
                    SessionSource.is_current.is_(True),
                )
            )
            if record is None or asset is None or attachment is None:
                raise KeyError(source_asset_id)
            validate_source_attachment(session, session_id, asset)
            if (
                expected_session_revision is not None
                and record.revision != expected_session_revision
            ):
                raise RevisionConflict(
                    "The session changed before its subtitle source was adopted."
                )
            if asset.artifact_id is None:
                raise KeyError(asset.artifact_id)
            result = adopt_subtitle_source_in_session(
                session, self.artifacts, session_id, asset.artifact_id
            )
            select_source_path(session, session_id, asset.artifact_id)
            if not result["reused"]:
                record.revision += 1
                record.updated_at = utcnow()
            result["session_revision"] = record.revision
            result["source_asset_id"] = source_asset_id
            return result

    def detach(self, session_id: str, attachment_id: str, expected_revision: int) -> None:
        with self.database.immediate_session() as session:
            require_current_session_access(session, session_id, ProjectAction.EDIT)
            attachment = session.get(SessionSource, attachment_id)
            if attachment is None or attachment.session_id != session_id:
                raise KeyError(attachment_id)
            if attachment.revision != expected_revision:
                raise RevisionConflict("The source attachment changed in another client.")
            if attachment.role == "primary" and attachment.is_current:
                select_source_path(session, session_id, None)
            session.delete(attachment)

    def rename(
        self, source_asset_id: str, expected_revision: int, display_name: str
    ) -> dict[str, Any]:
        with self.database.immediate_session() as session:
            require_source_asset_access(session, source_asset_id, ProjectAction.EDIT)
            reference_filter = source_reference_visibility_clause()
            asset = session.get(SourceAsset, source_asset_id)
            if asset is None:
                raise KeyError(source_asset_id)
            if asset.revision != expected_revision:
                raise RevisionConflict("The source asset changed in another client.")
            asset.display_name = display_name.strip()
            asset.revision += 1
            asset.updated_at = utcnow()
            session.flush()
            references = int(
                session.scalar(
                    select(func.count())
                    .select_from(SessionSource)
                    .where(SessionSource.source_asset_id == asset.id, reference_filter)
                )
                or 0
            )
            current = int(
                session.scalar(
                    select(func.count())
                    .select_from(SessionSource)
                    .where(
                        SessionSource.source_asset_id == asset.id,
                        reference_filter,
                        SessionSource.is_current.is_(True),
                    )
                )
                or 0
            )
            return self._asset_payload(
                asset, reference_count=references, current_reference_count=current
            )

    def set_state(self, source_asset_id: str, expected_revision: int, state: str) -> dict[str, Any]:
        if state not in {"current", "trashed"}:
            raise ValueError("Unsupported source lifecycle state.")
        with self.database.immediate_session() as session:
            require_source_asset_access(session, source_asset_id, ProjectAction.EDIT)
            reference_filter = source_reference_visibility_clause()
            asset = session.get(SourceAsset, source_asset_id)
            if asset is None:
                raise KeyError(source_asset_id)
            if asset.revision != expected_revision:
                raise RevisionConflict("The source asset changed in another client.")
            references = int(
                session.scalar(
                    select(func.count())
                    .select_from(SessionSource)
                    .where(SessionSource.source_asset_id == asset.id, reference_filter)
                )
                or 0
            )
            current = int(
                session.scalar(
                    select(func.count())
                    .select_from(SessionSource)
                    .where(
                        SessionSource.source_asset_id == asset.id,
                        reference_filter,
                        SessionSource.is_current.is_(True),
                    )
                )
                or 0
            )
            in_use = bool(references)
            if state == "trashed" and type(current_execution_actor.get()) is UserActor:
                in_use = bool(
                    session.scalar(
                        select(exists().where(SessionSource.source_asset_id == asset.id))
                    )
                )
            if state == "trashed" and in_use:
                raise ValueError("Detach this source from its projects before moving it to trash.")
            asset.state = state
            asset.metadata_json = {
                key: value
                for key, value in (asset.metadata_json or {}).items()
                if key != "purge_after"
            }
            if state == "trashed" and (after := deleted_after(session, utcnow())):
                asset.metadata_json = {**asset.metadata_json, "purge_after": after.isoformat()}
            asset.revision += 1
            asset.updated_at = utcnow()
            session.flush()
            return self._asset_payload(
                asset, reference_count=references, current_reference_count=current
            )

    def list(
        self,
        *,
        session_id: str | None = None,
        workspace_id: str | None = None,
        include_trashed: bool = False,
        view: str = "full",
    ) -> list[dict[str, Any]]:
        if view not in {"full", "compact"}:
            raise ValueError("Source view must be full or compact.")
        with self.database.session() as session:
            if session_id:
                require_current_session_access(session, session_id, ProjectAction.READ)
                selected_workspace = None
            else:
                selected_workspace = require_source_library_workspace(
                    session, ProjectAction.READ, workspace_id=workspace_id
                )
            reference_filter = source_reference_visibility_clause()
            if view == "compact":
                return self._compact_list(
                    session,
                    session_id,
                    include_trashed,
                    workspace_id=selected_workspace,
                    reference_filter=reference_filter,
                )
            if session_id:
                rows = session.execute(
                    select(SessionSource, SourceAsset, Artifact.relative_path)
                    .join(SourceAsset, SourceAsset.id == SessionSource.source_asset_id)
                    .outerjoin(Artifact, Artifact.id == SourceAsset.artifact_id)
                    .where(SessionSource.session_id == session_id)
                    .order_by(SessionSource.updated_at.desc())
                ).all()
                asset_ids = {asset.id for _link, asset, _path in rows}
                counts = (
                    {
                        asset_id: count
                        for asset_id, count in session.execute(
                            select(SessionSource.source_asset_id, func.count())
                            .where(SessionSource.source_asset_id.in_(asset_ids), reference_filter)
                            .group_by(SessionSource.source_asset_id)
                        ).all()
                    }
                    if asset_ids
                    else {}
                )
                current_counts = (
                    {
                        asset_id: count
                        for asset_id, count in session.execute(
                            select(SessionSource.source_asset_id, func.count())
                            .where(
                                SessionSource.source_asset_id.in_(asset_ids),
                                reference_filter,
                                SessionSource.is_current.is_(True),
                            )
                            .group_by(SessionSource.source_asset_id)
                        ).all()
                    }
                    if asset_ids
                    else {}
                )
                return [
                    self._asset_payload(
                        asset,
                        managed_path=self._managed_source_path(relative_path),
                        reference_count=int(counts.get(asset.id, 0)),
                        current_reference_count=int(current_counts.get(asset.id, 0)),
                    )
                    | {
                        "attachment": {
                            "id": link.id,
                            "role": link.role,
                            "is_current": link.is_current,
                            "revision": link.revision,
                        }
                    }
                    for link, asset, relative_path in rows
                ]
            statement = select(SourceAsset).order_by(SourceAsset.updated_at.desc())
            if selected_workspace is not None:
                statement = statement.where(SourceAsset.workspace_id == selected_workspace)
            if not include_trashed:
                statement = statement.where(SourceAsset.state != "trashed")
            assets = list(session.scalars(statement).all())
            asset_ids = [asset.id for asset in assets]
            counts = {
                asset_id: count
                for asset_id, count in session.execute(
                    select(SessionSource.source_asset_id, func.count())
                    .where(SessionSource.source_asset_id.in_(asset_ids), reference_filter)
                    .group_by(SessionSource.source_asset_id)
                ).all()
            }
            current_counts = {
                asset_id: count
                for asset_id, count in session.execute(
                    select(SessionSource.source_asset_id, func.count())
                    .where(
                        SessionSource.is_current.is_(True),
                        SessionSource.source_asset_id.in_(asset_ids),
                        reference_filter,
                    )
                    .group_by(SessionSource.source_asset_id)
                ).all()
            }
            return [
                self._asset_payload(
                    asset,
                    reference_count=int(counts.get(asset.id, 0)),
                    current_reference_count=int(current_counts.get(asset.id, 0)),
                )
                for asset in assets
            ]

    @staticmethod
    def _compact_list(
        session: Session,
        session_id: str | None,
        include_trashed: bool,
        *,
        workspace_id: str | None,
        reference_filter: ColumnElement[bool],
    ) -> list[dict[str, Any]]:
        fields = (
            "id",
            "workspace_id",
            "artifact_id",
            "display_name",
            "kind",
            "mime_type",
            "size_bytes",
            "content_hash",
            "state",
            "revision",
            "created_at",
            "updated_at",
        )
        statement = select(*(getattr(SourceAsset, key) for key in fields))
        if workspace_id is not None:
            statement = statement.where(SourceAsset.workspace_id == workspace_id)
        if session_id:
            statement = (
                statement.add_columns(
                    SessionSource.id.label("attachment_id"),
                    SessionSource.role,
                    SessionSource.is_current,
                    SessionSource.revision.label("attachment_revision"),
                )
                .join(SessionSource, SessionSource.source_asset_id == SourceAsset.id)
                .where(SessionSource.session_id == session_id)
                .order_by(SessionSource.updated_at.desc(), SessionSource.id)
            )
        else:
            statement = statement.order_by(SourceAsset.updated_at.desc(), SourceAsset.id)
            if not include_trashed:
                statement = statement.where(SourceAsset.state != "trashed")
        rows = session.execute(statement).mappings().all()
        ids = {row["id"] for row in rows}
        counts = (
            {
                row[0]: (int(row[1]), int(row[2]))
                for row in session.execute(
                    select(
                        SessionSource.source_asset_id,
                        func.count(),
                        func.sum(case((SessionSource.is_current.is_(True), 1), else_=0)),
                    )
                    .where(SessionSource.source_asset_id.in_(ids), reference_filter)
                    .group_by(SessionSource.source_asset_id)
                )
            }
            if ids
            else {}
        )
        # Kept with the details of a source, which are read for the trash alone.
        in_trash = [row["id"] for row in rows if row["state"] == "trashed"]
        dates: dict[str, str | None] = {}
        for batch in in_batches(in_trash):
            for asset_id, after in session.execute(
                select(SourceAsset.id, SourceAsset.metadata_json["purge_after"].as_string()).where(
                    SourceAsset.id.in_(batch)
                )
            ):
                dates[asset_id] = after
        items = []
        for row in rows:
            item = {key: row[key] for key in fields}
            item["purge_after"] = dates.get(row["id"])
            for key in ("created_at", "updated_at"):
                item[key] = item[key].isoformat()
            item["reference_count"], item["current_reference_count"] = counts.get(row["id"], (0, 0))
            if session_id:
                item["attachment"] = {
                    "id": row["attachment_id"],
                    "role": row["role"],
                    "is_current": row["is_current"],
                    "revision": row["attachment_revision"],
                }
            items.append(item)
        return items

    def references(
        self, source_asset_id: str, *, limit: int = 50, offset: int = 0
    ) -> dict[str, Any]:
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError("Reference limit must be 1–100 and offset must not be negative.")
        with self.database.session() as session:
            require_source_asset_access(session, source_asset_id)
            if (
                session.scalar(select(SourceAsset.id).where(SourceAsset.id == source_asset_id))
                is None
            ):
                raise KeyError(source_asset_id)
            predicate = (
                SessionSource.source_asset_id == source_asset_id
            ) & source_reference_visibility_clause()
            total = int(
                session.scalar(select(func.count()).select_from(SessionSource).where(predicate))
                or 0
            )
            rows = session.execute(
                select(
                    SessionSource.id.label("attachment_id"),
                    SessionRecord.id.label("session_id"),
                    SessionRecord.name.label("session_name"),
                    SessionRecord.workflow_kind,
                    SessionRecord.source_language,
                    SessionRecord.target_language,
                    SessionRecord.status,
                    SessionSource.role,
                    SessionSource.is_current,
                    SessionSource.updated_at,
                    SessionRecord.trashed_at,
                )
                .join(SessionRecord, SessionRecord.id == SessionSource.session_id)
                .where(predicate)
                .order_by(
                    SessionSource.is_current.desc(),
                    SessionSource.updated_at.desc(),
                    SessionRecord.name,
                    SessionRecord.id,
                    SessionSource.id,
                )
                .limit(limit)
                .offset(offset)
            ).mappings()
            items = []
            for row in rows:
                item = dict(row)
                item["updated_at"] = row["updated_at"].isoformat()
                if item.pop("trashed_at") is not None:
                    item["status"] = "trashed"
                items.append(item)
            return {
                "items": items,
                "total": total,
                "offset": offset,
                "next_offset": offset + limit if offset + limit < total else None,
            }
