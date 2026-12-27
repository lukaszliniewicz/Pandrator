"""Forward-only importer from the Qt-era database and portable JSON files."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import func, select

from pandrator.runtime import DataPaths, startup_status

from . import block_content as _block_content  # noqa: F401  (keeps each block's content hash)
from .artifacts import ArtifactService
from .database import SCHEMA_HEAD, Database, upgrade_database
from .models import (
    Artifact,
    AudioTake,
    Document,
    DocumentRevision,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationSegment,
    Provider,
    ProviderModel,
    Segment,
    SessionRecord,
    WorkspaceSetting,
    new_id,
)
from .projects.identity import create_session_project
from .settings_identity import settings_workspace_id
from .sound_project_revisions import activate_speech_revision

MIGRATION_VERSION = 1
GENERATION_PROMOTION_VERSION = 1
_SECRET_KEYS = {"api_key", "token", "password", "secret", "access_token", "refresh_token"}
logger = logging.getLogger(__name__)

logger = logging.getLogger(__name__)


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)


def _load_json(path: Path) -> Any:
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None


def _web_schema(path: Path) -> str | None:
    """Return the Alembic revision recorded by a readable web database."""
    if not path.is_file():
        return None
    try:
        with closing(sqlite3.connect(path)) as connection:
            row = connection.execute("SELECT version_num FROM alembic_version").fetchone()
    except sqlite3.DatabaseError:
        return None
    return str(row[0]) if row else None


def _redact_mapping(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: (None if key.lower() in _SECRET_KEYS else _redact_mapping(item))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_mapping(item) for item in value]
    return value


def _legacy_settings(paths: DataPaths) -> dict[str, Any]:
    if paths.legacy_database.is_file():
        try:
            with closing(sqlite3.connect(paths.legacy_database)) as connection:
                row = connection.execute("SELECT payload_json FROM app_settings_current WHERE singleton_id = 1").fetchone()
            if row:
                payload = json.loads(row[0])
                if isinstance(payload, dict):
                    return payload
        except (sqlite3.DatabaseError, json.JSONDecodeError):
            pass
    payload = _load_json(paths.root / "global_settings.json")
    if isinstance(payload, dict) and isinstance(payload.get("settings"), dict):
        return payload["settings"]
    return payload if isinstance(payload, dict) else {}


def _legacy_session_rows(paths: DataPaths) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if paths.legacy_database.is_file():
        try:
            with closing(sqlite3.connect(paths.legacy_database)) as connection:
                connection.row_factory = sqlite3.Row
                rows = [dict(row) for row in connection.execute("SELECT * FROM sessions WHERE trashed_at IS NULL")]
        except sqlite3.DatabaseError:
            rows = []
    known = {str(row.get("session_name")) for row in rows}
    if paths.legacy_outputs.is_dir():
        for child in paths.legacy_outputs.iterdir():
            if child.is_dir() and child.name != ".trash" and child.name not in known:
                rows.append({"session_name": child.name, "session_path": str(child), "status": "idle"})
    return rows


def _copy_sqlite_database(source: Path, target: Path) -> None:
    """Copy one SQLite database with SQLite's own online backup.

    In WAL mode a database file holds only what has been checkpointed: the
    newest commits wait in the ``-wal`` file beside it, so a byte copy can miss
    them and a copy taken during a write can be torn. The backup reads through
    the source connection and writes one self-contained file.
    """
    try:
        with (
            closing(sqlite3.connect(source, timeout=30)) as source_connection,
            closing(sqlite3.connect(target)) as target_connection,
        ):
            source_connection.backup(target_connection)
    except sqlite3.DatabaseError:
        # A damaged or non-database file is still worth keeping a copy of.
        logger.warning("Could not back up %s with SQLite; copying its bytes instead.", source)
        target.unlink(missing_ok=True)
        shutil.copy2(source, target)


def create_metadata_backup(paths: DataPaths) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup = paths.backups / f"pre-web-{stamp}"
    backup.mkdir(parents=True, exist_ok=False)
    for database in (paths.legacy_database, paths.database):
        if database.is_file():
            _copy_sqlite_database(database, backup / database.name)
    candidates = [paths.root / "global_settings.json", paths.root / "config.json"]
    for candidate in candidates:
        if candidate.is_file():
            shutil.copy2(candidate, backup / candidate.name)
    if paths.legacy_outputs.is_dir():
        for config in paths.legacy_outputs.glob("*/session_config.json"):
            target = backup / "sessions" / config.parent.name / config.name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(config, target)
    return backup


def _import_providers(database: Database, settings: dict[str, Any]) -> int:
    llm = settings.get("llm") if isinstance(settings.get("llm"), dict) else {}
    configs = llm.get("provider_configs") if isinstance(llm, dict) else []
    default_model = str(llm.get("default_model") or "") if isinstance(llm, dict) else ""
    count = 0
    with database.immediate_session() as session:
        from .accounts.identity import initial_personal_workspace

        workspace_id = initial_personal_workspace(session).id
        for raw in configs if isinstance(configs, list) else []:
            if not isinstance(raw, dict):
                continue
            provider_key = str(raw.get("provider") or "custom")
            provider_label = str(raw.get("name") or raw.get("label") or raw.get("id") or provider_key)
            provider = Provider(
                workspace_id=workspace_id,
                kind="llm",
                provider_key=provider_key,
                label=provider_label,
                enabled=bool(raw.get("enabled", True)),
                base_url=str(raw.get("base_url") or raw.get("api_base") or "") or None,
                secret_ref=str(raw.get("secret_ref") or "") or None,
                options_json=_redact_mapping({key: value for key, value in raw.items() if key != "models"}),
            )
            session.add(provider)
            session.flush()
            for model_raw in raw.get("models", []):
                model = {"id": model_raw} if isinstance(model_raw, str) else model_raw
                if not isinstance(model, dict) or not str(model.get("id") or "").strip():
                    continue
                model_id = str(model["id"]).strip()
                canonical = f"{provider_key}/{model_id}"
                session.add(
                    ProviderModel(
                        provider_id=provider.id,
                        model_id=model_id,
                        is_default=default_model in {model_id, canonical},
                        default_temperature=model.get("default_temperature"),
                        default_reasoning_effort=str(model.get("default_reasoning_effort") or "") or None,
                        input_cost_per_million=model.get("input_cost_per_million"),
                        cached_input_cost_per_million=model.get("cached_input_cost_per_million"),
                        output_cost_per_million=model.get("output_cost_per_million"),
                    )
                )
            count += 1
    return count


def _sentence_text(item: dict[str, Any]) -> str:
    for key in ("processed_sentence", "sentence", "original_sentence", "text"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _import_sentences(database: Database, legacy_path: Path, record: SessionRecord) -> int:
    candidates = list(legacy_path.glob("*_sentences.json"))
    if not candidates:
        return 0
    payload = _load_json(candidates[0])
    if not isinstance(payload, list):
        return 0
    normalized = [item for item in payload if isinstance(item, dict) and _sentence_text(item)]
    if not normalized:
        return 0
    digest = hashlib.sha256(
        json.dumps(normalized, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    with database.session() as session:
        document = Document(session_id=record.id, stage="legacy_text")
        session.add(document)
        session.flush()
        revision = DocumentRevision(document_id=document.id, revision_number=1, content_hash=digest, reviewed=True)
        session.add(revision)
        session.flush()
        for index, item in enumerate(normalized):
            session.add(
                Segment(
                    revision_id=revision.id,
                    ordinal=index,
                    start_ms=item.get("start_ms"),
                    end_ms=item.get("end_ms"),
                    text=_sentence_text(item),
                    speaker=str(item.get("speaker") or "") or None,
                    metadata_json=_redact_mapping(item),
                )
            )
        document.active_revision_id = revision.id
    return len(normalized)


def _import_generation(database: Database, legacy_path: Path, record: SessionRecord) -> int:
    """Promote Qt sentence state and immutable WAV variants into web entities."""
    candidates = list(legacy_path.glob("*_sentences.json"))
    payload = _load_json(candidates[0]) if candidates else None
    normalized = [item for item in payload if isinstance(item, dict) and _sentence_text(item)] if isinstance(payload, list) else []
    if not normalized:
        return 0
    digest = hashlib.sha256(json.dumps(normalized, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    with database.session() as session:
        if session.scalar(select(GenerationPlan.id).where(GenerationPlan.session_id == record.id)):
            return 0
        document = session.scalar(select(Document).where(Document.session_id == record.id, Document.stage == "legacy_text"))
        source_revision_id = document.active_revision_id if document else None
        source_segments = list(session.scalars(select(Segment).where(Segment.revision_id == source_revision_id).order_by(Segment.ordinal)).all()) if source_revision_id else []
        plan = GenerationPlan(session_id=record.id)
        session.add(plan)
        session.flush()
        revision = GenerationPlanRevision(
            plan_id=plan.id,
            source_revision_id=source_revision_id,
            revision_number=1,
            settings_json={"imported_from": "qt", "legacy_path": str(legacy_path)},
            content_hash=digest,
        )
        session.add(revision)
        session.flush()
        activate_speech_revision(session, plan, revision.id)
        by_number: dict[str, GenerationSegment] = {}
        for index, item in enumerate(normalized):
            number = str(item.get("sentence_number") or index + 1)
            segment = GenerationSegment(
                plan_id=revision.plan_id,
                plan_revision_id=revision.id,
                ordinal=index,
                source_segment_ids_json=[source_segments[index].id] if index < len(source_segments) else [],
                node_kind="chapter_marker" if str(item.get("chapter") or "").lower() == "yes" else "paragraph",
                paragraph_break_after=(
                    str(item.get("paragraph") or "").lower() == "yes"
                    or str(item.get("chapter") or "").lower() == "yes"
                    or int(item.get("silence_after_ms") or 0) >= 500
                ),
                text=_sentence_text(item),
                language=str(item.get("language") or "") or None,
                silence_after_ms=int(item.get("silence_after_ms") or 0),
                marked=bool(item.get("marked", False)),
                removed=bool(item.get("removed", False)),
                status="completed" if item.get("tts_generated") == "yes" else "ready",
            )
            session.add(segment)
            session.flush()
            by_number[number] = segment

        artifacts = list(session.scalars(select(Artifact).where(Artifact.session_id == record.id, Artifact.relative_path.like("%.wav"))).all())
        artifacts.sort(key=lambda item: ("audio_variants" in item.relative_path.lower() or "rvc" in item.relative_path.lower(), item.relative_path))
        active_by_segment: dict[str, AudioTake] = {}
        for artifact in artifacts:
            filename = Path(artifact.relative_path).name
            match = re.search(r"_sentence_(?P<number>.+)\.wav$", filename, re.IGNORECASE)
            if not match:
                continue
            segment = by_number.get(match.group("number"))
            if segment is None:
                continue
            is_rvc = "audio_variants" in artifact.relative_path.lower() or "rvc" in artifact.relative_path.lower()
            parent = active_by_segment.get(segment.id) if is_rvc else None
            take = AudioTake(
                generation_segment_id=segment.id,
                artifact_id=artifact.id,
                parent_take_id=parent.id if parent else None,
                kind="rvc" if is_rvc else "tts",
                status="completed",
                is_active=True,
            )
            previous = active_by_segment.get(segment.id)
            if previous is not None:
                previous.is_active = False
            session.add(take)
            session.flush()
            active_by_segment[segment.id] = take
        return len(by_number)


def import_legacy_data(paths: DataPaths) -> dict[str, Any]:
    paths.ensure()
    if not paths.migration_marker.is_file() and not paths.migration_in_progress.is_file():
        recovered_schema = _web_schema(paths.database)
        if recovered_schema is not None:
            _atomic_json(
                paths.migration_marker,
                {
                    "version": MIGRATION_VERSION,
                    "status": "complete",
                    "recovered_at": datetime.now(timezone.utc).isoformat(),
                },
            )
            logger.warning(
                "The migration marker was missing; kept the existing database (schema %s).",
                recovered_schema,
            )
    if paths.migration_marker.is_file():
        result = _load_json(paths.migration_marker) or {
            "version": MIGRATION_VERSION,
            "status": "complete",
        }
        current_schema = _web_schema(paths.database)
        if current_schema != SCHEMA_HEAD:
            startup_status.report(startup_status.BACKUP)
            create_metadata_backup(paths)
        upgrade_database(paths.database)
        promoted = 0
        promotion_version = int(result.get("generation_promotion_version") or 0)
        promotion_changed = promotion_version < GENERATION_PROMOTION_VERSION
        if promotion_changed:
            database = Database(paths.database)
            try:
                with database.session() as session:
                    records = list(session.scalars(select(SessionRecord)).all())
                    for item in records:
                        session.expunge(item)
                for record in records:
                    legacy_path = Path(record.legacy_path).resolve() if record.legacy_path else None
                    if legacy_path and legacy_path.is_dir():
                        promoted += _import_generation(database, legacy_path, record)
            finally:
                database.dispose()
            result["generation_promotion_version"] = GENERATION_PROMOTION_VERSION
        if (
            promoted
            or promotion_changed
            or result.get("web_schema") != SCHEMA_HEAD
        ):
            result["promoted_generation_segments"] = int(result.get("promoted_generation_segments") or 0) + promoted
            result["web_schema"] = SCHEMA_HEAD
            _atomic_json(paths.migration_marker, result)
        return result

    backup = create_metadata_backup(paths)
    _atomic_json(
        paths.migration_in_progress,
        {"status": "importing", "started_at": datetime.now(timezone.utc).isoformat()},
    )
    if paths.database.exists():
        incomplete = paths.database.with_name(f"{paths.database.name}.incomplete-{new_id()}")
        paths.database.replace(incomplete)

    try:
        upgrade_database(paths.database)
        database = Database(paths.database)
        try:
            settings = _legacy_settings(paths)
            with database.immediate_session() as session:
                workspace_id = settings_workspace_id(session)
                session.add(WorkspaceSetting(workspace_id=workspace_id, key="global", value_json=_redact_mapping(settings)))
            provider_count = _import_providers(database, settings)
            artifact_service = ArtifactService(database, paths)
            imported_sessions = 0
            imported_segments = 0
            imported_artifacts = 0
            for row in _legacy_session_rows(paths):
                name = str(row.get("session_name") or "Untitled Session")
                legacy_path = Path(str(row.get("session_path") or paths.legacy_outputs / name)).resolve()
                config = _load_json(legacy_path / "session_config.json")
                raw_state = config.get("state") if isinstance(config, dict) else None
                state = raw_state if isinstance(raw_state, dict) else {}
                raw_workflow = state.get("workflow")
                workflow = raw_workflow if isinstance(raw_workflow, dict) else {}
                record = SessionRecord(
                    name=name,
                    legacy_name=name,
                    legacy_path=str(legacy_path),
                    workflow_kind=str(workflow.get("workflow_kind") or ("voiceover" if row.get("dubbing_mode") else "audiobook")),
                    source_language=str(workflow.get("source_language") or state.get("original_language") or "auto"),
                    target_language=str(workflow.get("target_language") or state.get("target_language") or "") or None,
                    workflow_preset=str(workflow.get("workflow_preset") or "custom"),
                    included_stages_json=list(workflow.get("included_stages") or []),
                    status=str(row.get("status") or "idle"),
                )
                with database.session() as session:
                    create_session_project(session, record, legacy=True)
                    session.expunge(record)
                imported_sessions += 1
                if legacy_path.is_dir() and paths.root in legacy_path.parents:
                    imported_segments += _import_sentences(database, legacy_path, record)
                    for file_path in legacy_path.rglob("*"):
                        if not file_path.is_file() or file_path.name in {"session_config.json", "metadata.json"}:
                            continue
                        try:
                            artifact_service.register(
                                file_path,
                                kind=file_path.suffix.lower().lstrip(".") or "file",
                                role="legacy",
                                session_id=record.id,
                                calculate_hash=False,
                                metadata={"legacy": True},
                            )
                            imported_artifacts += 1
                        except (OSError, ValueError):
                            continue
                    _import_generation(database, legacy_path, record)

            with database.session() as session:
                validated_sessions = session.scalar(select(func.count()).select_from(SessionRecord)) or 0
        finally:
            database.dispose()
        if validated_sessions != imported_sessions:
            raise RuntimeError(
                f"Legacy migration validation failed: imported {imported_sessions}, database has {validated_sessions}."
            )
        result = {
            "version": MIGRATION_VERSION,
            "status": "complete",
            "database": paths.database.name,
            "backup": str(backup.relative_to(paths.root)),
            "sessions": imported_sessions,
            "segments": imported_segments,
            "artifacts": imported_artifacts,
            "providers": provider_count,
            "web_schema": SCHEMA_HEAD,
            "generation_promotion_version": GENERATION_PROMOTION_VERSION,
            "completed_at": datetime.now(timezone.utc).isoformat(),
        }
        _atomic_json(paths.migration_marker, result)
        paths.migration_in_progress.unlink(missing_ok=True)
        return result
    except Exception:
        if paths.database.exists():
            paths.database.unlink()
        paths.migration_in_progress.unlink(missing_ok=True)
        raise
