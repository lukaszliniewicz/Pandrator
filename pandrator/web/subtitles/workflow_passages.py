"""Subtitle cues put together as passages for a language model, and taken apart again."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

from ..artifacts.artifacts import sha256_file
from ..db.database import Database
from ..db.models import Artifact
from .logical_passages import (
    load_timing_reference,
    map_output_passages,
    passage_srt,
    pin_raw_source_passages,
    same_timing_language,
)
from .subtitle_records import SubtitleRecords


def resolve_run_passage_settings(
    session_id: str,
    payload_settings: dict[str, Any] | None,
    *,
    database=None,
) -> tuple[dict[str, int], int]:
    """Resolve the exact effective settings one run constructs with.

    Payload-provided values (resolved job settings or per-run overrides)
    win; otherwise the live session effective settings are read once.
    Invalid values raise instead of silently falling back to defaults.
    """
    from pandrator.logic.dubbing.source_passage_settings import (
        RUNTIME_TO_WEB,
        from_runtime_keys,
        normalize_source_passage_settings,
    )

    from ..settings.workspace_settings import WorkspaceSettingsService

    payload = dict(payload_settings or {})
    has_nested = isinstance(payload.get("source_passages"), dict)
    has_prefixed = any(key in payload for key in RUNTIME_TO_WEB)
    if has_nested or has_prefixed:
        effective = from_runtime_keys(payload)
        try:
            revision = int(payload.get("source_passage_settings_revision") or 0)
        except (TypeError, ValueError) as error:
            raise ValueError("source_passage_settings_revision must be an integer.") from error
        if revision == 0 and database is not None:
            # Provenance only: values stay exactly as the payload resolved
            # them; the live revision is recorded when readable.
            try:
                with database.session() as session:
                    live = WorkspaceSettingsService(database).get_in_session(
                        session, session_id, "source_passages"
                    )
                revision = int(live.get("revision") or 0)
            except (KeyError, TypeError, ValueError):
                revision = 0
        return effective, revision
    if database is None:
        raise ValueError("Source-passage settings are unavailable for this session.")
    with database.session() as session:
        snapshot = WorkspaceSettingsService(database).get_in_session(
            session, session_id, "source_passages"
        )
    return (
        normalize_source_passage_settings(snapshot["effective"]),
        int(snapshot.get("revision") or 0),
    )


class WorkflowPassages:
    """The passages of one stage: its input, its settings and its result."""

    def __init__(self, database: Database, subtitles: SubtitleRecords):
        self.database = database
        self.subtitles = subtitles

    def prepare_input(
        self,
        artifact: Artifact,
        source_path: Path,
        directory: Path,
        *,
        source_passage_settings: dict[str, Any] | None = None,
        source_passage_settings_revision: int | None = None,
    ) -> tuple[Path, list[dict[str, Any]], dict[int, str]]:
        with self.database.session() as session:
            managed = session.get(Artifact, artifact.id)
            if (
                managed is not None
                and managed.content_hash
                and sha256_file(source_path) != managed.content_hash
            ):
                raise ValueError(
                    "The subtitle file changed after its revision was saved. Import the updated file before processing it."
                )
            if source_passage_settings is None:
                # Resolved once here so construction matches the run ledger;
                # never a second live read mid-job.
                settings_session_id = managed.session_id if managed is not None else ""
                if settings_session_id is None:
                    raise KeyError(None)
                effective, revision = resolve_run_passage_settings(
                    settings_session_id,
                    None,
                    database=self.database,
                )
            else:
                from pandrator.logic.dubbing.source_passage_settings import (
                    normalize_source_passage_settings,
                )

                effective = normalize_source_passage_settings(source_passage_settings)
                revision = (
                    0
                    if source_passage_settings_revision is None
                    else int(source_passage_settings_revision)
                )
            rows = (
                pin_raw_source_passages(
                    session,
                    managed,
                    effective=effective,
                    settings_revision=revision,
                )
                if managed
                else []
            )
        if not rows:
            return source_path, [], self.subtitles.speaker_map(artifact, source_path)
        path = directory / f"{source_path.stem}.passages.srt"
        path.write_text(passage_srt(rows), encoding="utf-8")
        return (
            path,
            rows,
            {
                index + 1: str(row.get("speaker") or "")
                for index, row in enumerate(rows)
                if row.get("speaker")
            },
        )

    def display_settings(self, session_id: str) -> dict[str, Any]:
        from ..settings.settings_policy import adapt_runtime_settings
        from ..settings.workspace_settings import WorkspaceSettingsService

        with self.database.session() as session:
            effective = WorkspaceSettingsService(self.database).get_in_session(
                session,
                session_id,
                "subtitles",
            )["effective"]
        return adapt_runtime_settings("subtitles", effective)

    def run_ledger(
        self,
        session_id: str,
        requested_settings: dict[str, Any],
        *,
        effective: dict[str, int] | None = None,
        settings_revision: int | None = None,
    ) -> dict[str, Any]:
        """Pin effective source-passage settings into a run ledger (no writes).

        The caller resolves ``(effective, revision)`` once via
        :func:`resolve_run_passage_settings` and shares it with construction,
        so the ledger always describes what was actually built. Existing
        explicit keys (e.g. per-run overrides) are preserved.
        """
        from pandrator.logic.dubbing.source_passage_settings import (
            SOURCE_PASSAGE_POLICY_VERSION,
            normalize_source_passage_settings,
            source_passage_settings_hash,
            to_runtime_keys,
        )

        if effective is None or settings_revision is None:
            effective, settings_revision = resolve_run_passage_settings(
                session_id, requested_settings, database=self.database
            )
        live_effective = normalize_source_passage_settings(effective)
        live_revision = int(settings_revision)
        ledger = dict(requested_settings)
        # Flattened payloads carry only the prefixed runtime keys (never bare
        # min_chars-style names) plus the nested web-key snapshot.
        for key, value in to_runtime_keys(live_effective).items():
            ledger.setdefault(key, value)
        ledger.setdefault("source_passage_policy_version", SOURCE_PASSAGE_POLICY_VERSION)
        ledger.setdefault(
            "source_passage_settings_hash",
            source_passage_settings_hash(live_effective),
        )
        ledger.setdefault("source_passage_settings_revision", live_revision)
        ledger.setdefault("source_passages", deepcopy(live_effective))
        return ledger

    def render_output(
        self,
        source: Artifact,
        result: Any,
        inputs: list[dict[str, Any]],
        settings: dict[str, Any],
        language: str,
    ) -> tuple[list[dict[str, Any]] | None, dict[int, str]]:
        from pandrator.logic.dubbing.subtitle_projection import project_subtitle_display

        raw_rows = getattr(result, "logical_passages", None)
        if not inputs or raw_rows is None:
            return None, getattr(result, "speaker_by_subtitle", {})
        rows = map_output_passages(raw_rows, inputs)
        with self.database.session() as session:
            managed = session.get(Artifact, source.id)
            words, reference = load_timing_reference(session, managed) if managed else ([], None)
        display = project_subtitle_display(
            rows,
            {**dict(settings.get("_logical_passage_display") or {}), "subtitle_language": language},
            timing_words=words,
            match_source_words=same_timing_language(language, (reference or {}).get("language")),
        )
        Path(result.output_path).write_text(passage_srt(display), encoding="utf-8")
        return rows, {
            index + 1: str(row.get("speaker") or "")
            for index, row in enumerate(display)
            if row.get("speaker")
        }
