"""Persisted workflow prerequisite reads with borrowed database dependencies."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from pandrator.runtime import DataPaths

from .artifact_selection import selected_artifacts
from .database import Database
from .models import (
    Artifact,
    ArtifactEdge,
    GenerationPlan,
    GenerationPlanRevision,
    OutcomePlan,
    SessionRecord,
    SessionSetting,
    SessionSource,
    SourceAsset,
)
from .source_resolution import resolve_primary_source
from .workflow_fingerprints import (
    _stage_settings_fingerprint,
    dispatch_result_stage,
    dispatch_settings_fingerprint,
)
from .workflow_inputs import workflow_transformations

# Saved reviews of one stage form a chain; a longer one is not plausible.
_REVISION_CHAIN_LIMIT = 50


def _derives_from(session: Session, source_id: str, artifact_id: str, role: str) -> bool:
    """Whether an artifact descends from the source, through its own stage.

    A saved review stores a new revision derived from the previous revision
    of its stage, so the link to the stage's input sits on the first revision
    of the chain, not on the reviewed one.
    """

    current_id = artifact_id
    seen = {artifact_id}
    for _ in range(_REVISION_CHAIN_LIMIT):
        if session.get(ArtifactEdge, (source_id, current_id)) is not None:
            return True
        parent = session.scalar(
            select(Artifact)
            .join(ArtifactEdge, ArtifactEdge.parent_artifact_id == Artifact.id)
            .where(
                ArtifactEdge.child_artifact_id == current_id,
                Artifact.role == role,
                Artifact.id.not_in(seen),
            )
            .order_by(Artifact.created_at.desc(), Artifact.id)
            .limit(1)
        )
        if parent is None:
            return False
        metadata = parent.metadata_json if isinstance(parent.metadata_json, dict) else {}
        if str(metadata.get("source_artifact_id") or "") == source_id:
            return True
        seen.add(parent.id)
        current_id = parent.id
    return False


class WorkflowPrerequisiteService:
    """Read prerequisite state using only a borrowed database and data paths."""

    def __init__(self, database: Database, paths: DataPaths) -> None:
        self.database = database
        self.paths = paths

    def _latest_stage_input(
        self, session_id: str, prerequisite_roles: tuple[str, ...], *,
        authorization_guard: Callable[[Session], None] | None = None,
        authorize_input: Callable[[Session, str], None] | None = None,
    ) -> Artifact | None:
        with self.database.session() as session:
            if authorization_guard is not None:
                authorization_guard(session)
            candidates = list(
                session.scalars(
                    select(Artifact)
                    .where(
                        Artifact.session_id == session_id,
                        Artifact.role.in_(prerequisite_roles),
                    )
                    .order_by(Artifact.created_at.desc())
                ).all()
            )
            selected = selected_artifacts(session, session_id, candidates)
            by_role: dict[str, Artifact] = {}
            for item in selected.values():
                if item.role in prerequisite_roles:
                    by_role.setdefault(item.role, item)
            primary_source = (
                resolve_primary_source(session, session_id, authorize_input=authorize_input)
                if authorize_input is not None
                else resolve_primary_source(session, session_id)
            ).artifact
            if primary_source and primary_source.role in prerequisite_roles:
                by_role.setdefault(primary_source.role, primary_source)
            for item in candidates:
                if item.state == "current" and item.role != "upload":
                    by_role.setdefault(item.role, item)
            result = next((by_role[role] for role in prerequisite_roles if role in by_role), None)
            if result is not None:
                session.expunge(result)
            return result

    def _persisted_translation_input(
        self, session_id: str, artifact_id: str, *,
        authorization_guard: Callable[[Session], None] | None = None,
        authorize_input: Callable[[Session, str], None] | None = None,
    ) -> Artifact | None:
        """Return a safe persisted translation input, never a foreign artifact.

        Forked sessions may use a source attached from the source library, but
        no other cross-session artifact is a valid workflow input.  Invalid
        legacy settings deliberately fall back to the ordinary local
        prerequisite path instead of leaking an artifact across sessions.
        """

        if not artifact_id:
            return None
        with self.database.session() as session:
            if authorization_guard is not None:
                authorization_guard(session)
            if authorize_input is not None:
                authorize_input(session, artifact_id)
            candidate = session.get(Artifact, artifact_id)
            attached_ids = set(
                session.scalars(
                    select(Artifact.id)
                    .join(SourceAsset, SourceAsset.artifact_id == Artifact.id)
                    .join(
                        SessionSource,
                        SessionSource.source_asset_id == SourceAsset.id,
                    )
                    .where(SessionSource.session_id == session_id)
                ).all()
            )
            if (
                candidate is None
                or candidate.state == "deleted"
                or candidate.role
                not in {
                    "media_edit_subtitles",
                    "transcription",
                    "correction",
                    "upload",
                }
                or Path(candidate.relative_path).suffix.lower() != ".srt"
                or (candidate.session_id != session_id and candidate.id not in attached_ids)
            ):
                return None
            session.expunge(candidate)
            return candidate

    @staticmethod
    def _continuation_input_roles(
        definition_key: str,
        default_roles: tuple[str, ...],
        workflow_kind: str,
        input_choices: dict[str, Any],
        transformations: dict[str, Any],
    ) -> tuple[str, ...]:
        if definition_key == "translate":
            translation_parent = str(input_choices.get("translation") or "source")
            return (
                ("correction",)
                if translation_parent == "correction"
                else (
                    ("media_edit_subtitles",)
                    if workflow_kind == "media_edit"
                    else ("transcription", "upload")
                )
            )
        if definition_key not in {"optimize_tts", "generate_audio"}:
            return default_roles
        if definition_key == "generate_audio" and bool(
            transformations.get("llm_tts_document_optimization")
        ):
            return ("tts_optimized",)
        if workflow_kind == "audiobook":
            return ("prepared_text",)
        generation_parent = str(input_choices.get("generation") or "source")
        if workflow_kind == "media_edit" and generation_parent in {
            "source",
            "media_edit",
        }:
            return ("media_edit_subtitles",)
        return {
            "translation": ("translation",),
            "correction": ("correction",),
            "source": ("transcription", "upload"),
        }.get(generation_parent, default_roles)

    @staticmethod
    def _continuation_required_stages(
        workflow_kind: str,
        target_key: str,
        is_srt_source: bool,
        input_choices: dict[str, Any],
        transformations: dict[str, Any],
    ) -> set[str]:
        required = {target_key}
        if workflow_kind == "audiobook" and target_key in {"generate_audio", "export"}:
            required.update({"clean_source", "prepare_text"})
        elif target_key in {"generate_audio", "export"}:
            if workflow_kind != "media_edit" and not is_srt_source:
                required.add("transcribe")
            translation_parent = str(input_choices.get("translation") or "source")
            generation_parent = str(input_choices.get("generation") or "source")
            translation_required = (
                bool(transformations.get("translation")) or generation_parent == "translation"
            )
            if (
                bool(transformations.get("correction"))
                or generation_parent == "correction"
                or (translation_required and translation_parent == "correction")
            ):
                required.add("correct")
            if translation_required:
                required.add("translate")
        if bool(transformations.get("llm_tts_document_optimization")) and target_key in {
            "generate_audio",
            "export",
        }:
            required.add("optimize_tts")
        return required

    @staticmethod
    def _continuation_stage_keys(included: Iterable[str], required: set[str]) -> set[str]:
        """Name the stages a continuation may run: included ones and required ones.

        Including ``optimize_tts`` only turns speech optimisation on. It runs as
        a step of its own when it optimises the document before generation, and
        ``_continuation_required_stages`` then requires it.
        """

        return (set(included) - {"optimize_tts"}) | required

    def _current_stage_fingerprint(
        self,
        stage_key: str,
        settings: dict[str, Any],
        *,
        session_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Fingerprint of the settings a stage would run with right now.

        LLM-backed stages are hydrated first so the effective (default) model
        is compared instead of the raw request shape.  ``None`` means the
        fingerprint cannot be computed (for example the provider is no longer
        configured), in which case the artifact must simply be reused.
        """
        backend = (
            str(settings.get("translation_backend") or settings.get("backend") or "llm")
            .strip()
            .lower()
        )
        if stage_key == "translate" and backend == "deepl":
            return _stage_settings_fingerprint(stage_key, settings)
        stage_alias = "correction" if stage_key == "correct" else "translation"
        try:
            hydrated = self._with_database_llm_settings(
                dict(settings), stage_alias, session_id=session_id
            )
        except ValueError:
            return None
        return _stage_settings_fingerprint(stage_key, hydrated)

    def _continuation_freshness(
        self,
        session_id: str,
        stage_key: str,
        settings: dict[str, Any],
        existing: Artifact | None,
        source: Artifact | None,
    ) -> dict[str, Any]:
        """Return the exact prerequisite-reuse decision and its UI reasons."""

        if existing is None:
            return {
                "settings_match": False,
                "source_match": False,
                "reasons": ["missing_artifact"],
                "changed_fields": [],
                "stored": None,
                "current": None,
                "settings_evidence": None,
            }
        expected_settings_hash = hashlib.sha256(
            json.dumps(
                settings,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode("utf-8")
        ).hexdigest()
        metadata = existing.metadata_json if isinstance(existing.metadata_json, dict) else {}
        expected_hashes = {expected_settings_hash}
        raw_settings_match = bool(
            existing.settings_hash == expected_settings_hash
            or str(metadata.get("requested_settings_hash") or "") == expected_settings_hash
        )
        if not raw_settings_match and stage_key in {"correct", "translate"}:
            stage_alias = "correction" if stage_key == "correct" else "translation"
            try:
                hydrated = self._with_database_llm_settings(
                    dict(settings), stage_alias, session_id=session_id
                )
            except ValueError:
                hydrated = None
            if hydrated is not None:
                expected_hashes.add(
                    hashlib.sha256(
                        json.dumps(
                            hydrated,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                            default=str,
                        ).encode("utf-8")
                    ).hexdigest()
                )
        fallback = bool(
            existing.settings_hash in expected_hashes
            or str(metadata.get("requested_settings_hash") or "") == expected_settings_hash
        )
        stored = metadata.get("settings_fingerprint")
        current = None
        changed_fields: list[str] = []
        settings_match = fallback
        settings_reason = None
        settings_evidence = "settings_hash" if fallback else None
        stored_fingerprint = stored if isinstance(stored, dict) and stored else None
        stored_dispatch = bool(
            stored_fingerprint is not None
            and stored_fingerprint.get("executor") == "dispatch"
        )
        dispatch_checked = False
        if stage_key in {"correct", "translate"} and not fallback:
            evidence: dict[str, Any] | None = None
            if stored_dispatch:
                evidence = stored_fingerprint
            else:
                # Older dispatch artifacts have no fingerprint; their own
                # metadata is enough to reconstruct what the run was asked to do.
                dispatch_run_id = str(metadata.get("dispatch_run_id") or "").strip()
                dispatch_kind = str(metadata.get("dispatch_kind") or "").strip()
                dispatch_language = metadata.get("language")
                if (
                    dispatch_run_id
                    and dispatch_kind
                    and (
                        dispatch_result_stage(dispatch_kind, existing.role) != "translate"
                        or str(dispatch_language or "").strip()
                    )
                ):
                    evidence = dispatch_settings_fingerprint(
                        dispatch_kind,
                        str(dispatch_language or ""),
                        output_role=existing.role,
                    )
            # The artifact's own role decides what a correction result stands
            # for, so a corrected translation recorded before the fingerprint
            # named its output role still counts for the translation stage.
            if evidence is not None and dispatch_result_stage(
                str(evidence.get("dispatch_kind") or ""),
                str(evidence.get("output_role") or existing.role or ""),
            ) == stage_key:
                dispatch_checked = True
                if stage_key == "correct":
                    settings_match = True
                    settings_evidence = "dispatch_result"
                else:
                    expected_language = self._current_target_language(session_id, settings)
                    stored_language = str(
                        evidence.get("target_language")
                        or str(metadata.get("language") or "").strip().casefold()
                    )
                    if not expected_language or stored_language == expected_language:
                        settings_match = True
                        settings_evidence = "dispatch_result"
                    else:
                        settings_match = False
                        settings_reason = "settings_changed"
                        changed_fields = ["target_language"]
                        settings_evidence = None
                        stored = {"target_language": stored_language}
                        current = {"target_language": expected_language}
            elif stored_dispatch or evidence is not None:
                # A dispatch fingerprint for another stage, or one that cannot
                # describe the stage at all, is no evidence either way. It must
                # not be compared with the managed fingerprint.
                dispatch_checked = True
                settings_match = False
                settings_reason = "settings_unverifiable"
                settings_evidence = None
        if stage_key in {"correct", "translate"} and not dispatch_checked:
            if stored_fingerprint is not None and not stored_dispatch:
                current = self._current_stage_fingerprint(
                    stage_key, settings, session_id=session_id
                )
                if current is None:
                    # Keep the current artifact if the old provider configuration
                    # cannot be reconstructed. This is the continuation behavior
                    # that preflight must mirror.
                    settings_match = True
                    if settings_evidence is None:
                        settings_evidence = "current_settings_unavailable"
                else:
                    settings_match = stored_fingerprint == current
                    if settings_match:
                        settings_evidence = "settings_fingerprint"
                    else:
                        settings_reason = "settings_changed"
                        settings_evidence = None
                        changed_fields = sorted(
                            key
                            for key in set(stored_fingerprint) | set(current)
                            if stored_fingerprint.get(key) != current.get(key)
                        )
        if stage_key == "prepare_text" and not fallback:
            # The artifact's settings hash covers the run's private settings
            # too, so it never equals the stage settings. The preparation
            # settings it was segmented with are compared instead.
            compared = self._preparation_settings(session_id, settings, existing)
            if compared is not None:
                stored_preparation, current_preparation = compared
                differing = sorted(
                    key
                    for key in set(stored_preparation) | set(current_preparation)
                    if stored_preparation.get(key) != current_preparation.get(key)
                )
                if not differing:
                    settings_match = True
                    settings_evidence = "preparation_settings"
                else:
                    settings_reason = "settings_changed"
                    changed_fields = differing
                    stored = {key: stored_preparation.get(key) for key in differing}
                    current = {key: current_preparation.get(key) for key in differing}
        if (
            not settings_match
            and settings_reason is None
            and stage_key in {"correct", "translate"}
            and (metadata.get("reviewed") is True or metadata.get("saved_review") is True)
        ):
            # A saved review (a passage or cue edit, or its copy in a language
            # branch) is deliberate work, like an accepted dispatch result,
            # whether or not a person stands behind it as reviewed work:
            # running the stage again would discard it, so only rerun_stages
            # replaces it. A translation must still be in today's language.
            expected_language = (
                self._current_target_language(session_id, settings)
                if stage_key == "translate"
                else ""
            )
            stored_language = str(metadata.get("language") or "").strip().casefold()
            if not expected_language or stored_language == expected_language:
                settings_match = True
                settings_evidence = (
                    "reviewed_revision"
                    if metadata.get("reviewed") is True
                    else "saved_review"
                )
            else:
                settings_reason = "settings_changed"
                changed_fields = ["target_language"]
                stored = {"target_language": stored_language}
                current = {"target_language": expected_language}
        if not settings_match and settings_reason is None:
            # A legacy artifact can still be safely reused when its exact raw
            # hash matches. Without that evidence, continuation will rerun it.
            settings_reason = "settings_unverifiable"
            settings_evidence = None

        source_match = source is None
        if source is not None:
            source_match = str(metadata.get("source_artifact_id") or "") == source.id or (
                stage_key != "translate"
                and bool(source.content_hash)
                and str(metadata.get("source_content_hash") or "") == source.content_hash
            )
            if not source_match:
                with self.database.session() as session:
                    source_match = _derives_from(
                        session, source.id, existing.id, existing.role
                    )
        reasons = [reason for reason in (settings_reason,) if reason]
        if not source_match:
            reasons.append("source_lineage_changed")
        return {
            "settings_match": settings_match,
            "source_match": source_match,
            "reasons": reasons,
            "changed_fields": changed_fields,
            "stored": stored if isinstance(stored, dict) else None,
            "current": current,
            "settings_evidence": settings_evidence,
        }

    def _preparation_settings(
        self,
        session_id: str,
        settings: dict[str, Any],
        existing: Artifact,
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """The preparation settings a prepared text was made with, and today's.

        A prepared text records them; an older one is recovered from the plan
        revision stored from it, whose settings are the run's own settings
        when they hash to the artifact's settings hash. ``None`` when neither
        holds, so the stage cannot be shown to be unchanged.
        """
        from pandrator.logic.audiobook_chunking import audiobook_chunk_budget

        from .workflow_source import PREPARATION_SETTINGS_KEY, narration_preparation_settings

        record = self._session_record(session_id)
        source_language = str(record.source_language or "auto")
        workflow_kind = str(record.workflow_kind or "")
        metadata = existing.metadata_json if isinstance(existing.metadata_json, dict) else {}
        stored = metadata.get(PREPARATION_SETTINGS_KEY)
        if not isinstance(stored, dict):
            recovered = self._recovered_preparation_run_settings(session_id, existing)
            budget = recovered.get("_audiobook_chunk_budget") if recovered else None
            if recovered is None or not isinstance(budget, dict):
                return None
            captured = recovered.get("_audiobook_tts_settings")
            try:
                stored = narration_preparation_settings(
                    recovered,
                    captured if isinstance(captured, dict) else {},
                    budget,
                    source_language=source_language,
                    workflow_kind=workflow_kind,
                    policy_version=False,
                )
            except (KeyError, TypeError, ValueError):
                return None
        current_settings = dict(settings)
        captured_tts = current_settings.get("_audiobook_tts_settings")
        if not isinstance(captured_tts, dict):
            from .workspace_settings import WorkspaceSettingsService

            resolved, _ = WorkspaceSettingsService(self.database).resolve(session_id, ["tts"])
            captured_tts = dict(resolved.get("tts") or {})
        # As the stage's run resolves them: the captured TTS section is not
        # flattened into the preprocessor settings.
        for key in captured_tts:
            current_settings.pop(key, None)
        current_settings["_audiobook_tts_settings"] = captured_tts
        try:
            current = narration_preparation_settings(
                current_settings,
                captured_tts,
                audiobook_chunk_budget(current_settings, captured_tts, source_language),
                source_language=source_language,
                workflow_kind=workflow_kind,
                # A record made before the version was recorded is compared without it.
                policy_version="segment_policy_version" in stored,
            )
        except (KeyError, TypeError, ValueError):
            return None
        return stored, current

    def _recovered_preparation_run_settings(
        self, session_id: str, existing: Artifact
    ) -> dict[str, Any] | None:
        """A legacy prepared text's run settings, from a plan revision stored from it."""
        from .performance_plans import SPEAKER_PLAN_WAIVER_KEY

        if not existing.settings_hash:
            return None
        with self.database.session() as session:
            candidates = session.scalars(
                select(GenerationPlanRevision.settings_json)
                .join(GenerationPlan, GenerationPlan.id == GenerationPlanRevision.plan_id)
                .where(GenerationPlan.session_id == session_id)
                .order_by(GenerationPlanRevision.revision_number.desc())
            ).all()
        for value in candidates:
            if not isinstance(value, dict) or value.get("_source_artifact_id") != existing.id:
                continue
            settings = {
                key: item
                for key, item in value.items()
                if key not in {"_source_artifact_id", SPEAKER_PLAN_WAIVER_KEY}
            }
            digest = hashlib.sha256(
                json.dumps(
                    settings,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    default=str,
                ).encode("utf-8")
            ).hexdigest()
            if digest == existing.settings_hash:
                return settings
        return None

    def _current_target_language(
        self, session_id: str, settings: dict[str, Any]
    ) -> str:
        """Target language a translation stage would use now, casefolded."""

        requested = str(settings.get("target_language") or "").strip().casefold()
        if requested:
            return requested
        return (
            str(self._session_record(session_id).target_language or "")
            .strip()
            .casefold()
        )

    def settings_mismatches(
        self, session_id: str, target_stage: str = "generate_audio"
    ) -> list[dict[str, Any]]:
        """Report every prerequisite that continuation would rerun today.

        The response preserves the legacy ``stage`` and ``changed_fields``
        contract, while ``reasons`` distinguishes semantic changes from a
        legacy hash that cannot prove freshness and from broken source lineage.
        """
        return [
            {
                "stage": entry["stage"],
                "changed_fields": entry["changed_fields"],
                "reasons": entry["reasons"],
                "stored": entry["stored"],
                "current": entry["current"],
            }
            for entry in self.prerequisite_freshness(session_id, target_stage)
            if not (entry["settings_match"] and entry["source_match"])
        ]

    def prerequisite_freshness(
        self, session_id: str, target_stage: str = "generate_audio"
    ) -> list[dict[str, Any]]:
        """Report the reuse decision and its evidence for every evaluated stage.

        One entry per prerequisite stage that has a selected artifact, in
        workflow order.  ``settings_evidence`` states what a reuse rests on:
        ``settings_hash``, ``settings_fingerprint``, ``dispatch_result``,
        ``reviewed_revision``, ``preparation_settings``,
        ``current_settings_unavailable``, or ``None`` when nothing matched.
        """
        from .settings_policy import adapt_runtime_settings
        from .workflows import AUDIOBOOK_STAGES, DUBBING_STAGES, MEDIA_EDIT_STAGES
        from .workspace_settings import WorkspaceSettingsService

        record = self._session_record(session_id)
        upload = self._latest_stage_input(session_id, ("upload",))
        filename = (
            str(
                (upload.metadata_json or {}).get("original_filename") or upload.relative_path
            ).lower()
            if upload
            else ""
        )
        definitions = (
            AUDIOBOOK_STAGES
            if record.workflow_kind == "audiobook"
            else MEDIA_EDIT_STAGES
            if record.workflow_kind == "media_edit"
            else DUBBING_STAGES
        )
        if record.workflow_kind != "audiobook" and filename.endswith(".srt"):
            definitions = tuple(
                definition for definition in definitions if definition.key != "transcribe"
            )
        target_index = next(
            (
                index
                for index, definition in enumerate(definitions)
                if definition.key == target_stage
            ),
            None,
        )
        if target_index is None:
            raise ValueError(f"Unknown continuation stage: {target_stage}")
        with self.database.session() as session:
            outcome = session.scalar(
                select(OutcomePlan).where(OutcomePlan.session_id == session_id)
            )
            outcome_value = dict(outcome.value_json or {}) if outcome else {}
            transformations = workflow_transformations(session, session_id, outcome, self.database)
            selected = selected_artifacts(session, session_id)
            translation_setting = session.get(
                SessionSetting,
                (session_id, "translation"),
            )
            persisted_translation_settings = (
                dict(translation_setting.value_json or {})
                if translation_setting is not None
                and isinstance(translation_setting.value_json, dict)
                else {}
            )
        raw_input_choices = outcome_value.get("inputs")
        input_choices = raw_input_choices if isinstance(raw_input_choices, dict) else {}
        required = self._continuation_required_stages(
            record.workflow_kind,
            target_stage,
            filename.endswith(".srt"),
            input_choices,
            transformations,
        )
        stage_keys = self._continuation_stage_keys(record.included_stages_json or [], required)
        runnable = [
            definition
            for index, definition in enumerate(definitions)
            if index < target_index
            and definition.executable
            and definition.job_kind
            and definition.key in stage_keys
        ]
        section_map: dict[str, tuple[str, ...]] = {
            "clean_source": ("source_cleaning", "text"),
            "transcribe": ("stt", "subtitles"),
            "correct": ("correction", "subtitles"),
            "translate": ("translation", "subtitles"),
            "optimize_tts": ("text",),
            "prepare_text": ("text", "audio"),
            "generate_audio": ("text", "tts", "audio", "rvc", "output"),
            "export": ("output", "audio", "subtitles"),
        }
        settings_service = WorkspaceSettingsService(self.database)
        sections = list(
            dict.fromkeys(
                section
                for definition in runnable
                for section in section_map.get(definition.key, ())
            )
        )
        resolved, _ = settings_service.resolve(session_id, sections)
        evaluated: list[dict[str, Any]] = []
        for definition in runnable:
            stage_settings: dict[str, Any] = {}
            for section in section_map.get(definition.key, ()):
                stage_settings.update(adapt_runtime_settings(section, resolved.get(section, {})))
            input_roles = self._continuation_input_roles(
                definition.key,
                definition.prerequisite_roles,
                record.workflow_kind,
                input_choices,
                transformations,
            )
            source = None
            if definition.key == "translate":
                for persisted_source_id in (
                    str(stage_settings.get("source_artifact_id") or ""),
                    str(persisted_translation_settings.get("source_artifact_id") or ""),
                ):
                    if source is None and persisted_source_id:
                        source = self._persisted_translation_input(
                            session_id,
                            persisted_source_id,
                        )
            if source is None:
                source = self._latest_stage_input(session_id, input_roles)
            existing = selected.get(definition.key)
            if existing is None:
                continue
            freshness = self._continuation_freshness(
                session_id,
                definition.key,
                stage_settings,
                existing,
                source,
            )
            evaluated.append(
                {
                    "stage": definition.key,
                    "settings_match": freshness["settings_match"],
                    "source_match": freshness["source_match"],
                    "reasons": freshness["reasons"],
                    "changed_fields": freshness["changed_fields"],
                    "stored": freshness["stored"],
                    "current": freshness["current"],
                    "settings_evidence": freshness["settings_evidence"],
                    # The input the result was compared with; a plan that
                    # replaces it cannot reuse the result.
                    "source_artifact_id": source.id if source is not None else None,
                }
            )
        return evaluated

    def _session_record(self, session_id: str) -> SessionRecord:
        with self.database.session() as session:
            record = session.get(SessionRecord, session_id)
            if record is None:
                raise ValueError(f"Session not found: {session_id}")
            session.expunge(record)
            return record

    def _with_database_llm_settings(
        self,
        settings: dict[str, Any],
        stage: str,
        *,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        from .provider_settings import build_llm_settings

        aliases = {
            "correction": ("correction_model", "correct_model"),
            "translation": ("translation_model", "translate_model"),
            "tts_optimization": ("tts_optimization_model", "llm_model"),
        }
        requested = str(settings.get("model_name") or "").strip()
        for key in aliases[stage]:
            requested = requested or str(settings.get(key) or "").strip()
        if requested == "default":
            requested = ""
        llm_settings, resolved_model = build_llm_settings(
            self.database,
            self.paths,
            requested_model=requested,
            request_timeout_seconds=int(settings.get("request_timeout_seconds") or 600),
            session_id=session_id,
        )
        hydrated = {
            **settings,
            "llm_provider_configs": llm_settings.provider_configs,
            "llm_default_model": llm_settings.default_model,
            "request_timeout_seconds": llm_settings.request_timeout_seconds,
        }
        provider_binding_id = str(getattr(llm_settings, "provider_binding_id", "") or "").strip()
        hydrated[aliases[stage][0]] = (
            resolved_model if provider_binding_id else requested or resolved_model
        )
        return hydrated
