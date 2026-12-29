"""Shared answers about a speech plan revision's review and edit state."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import Any

from sqlalchemy import select

from pandrator.logic.audiobook_chunking import audiobook_chunk_budget

from . import models as m
from .performance_plans import SPEAKER_PLAN_WAIVER_KEY
from .plan_revision_operations import written_by_an_edit
from .settings_policy import BUILTIN_DEFAULTS, adapt_runtime_settings
from .workflow_stages import _generation_segmentation_settings


def _revision_id(revision: Any) -> str | None:
    if revision is None:
        return None
    if isinstance(revision, str):
        return revision or None
    return getattr(revision, "id", None) or None


def _revision_settings(session, revision: Any) -> dict[str, Any]:
    row = (
        session.get(m.GenerationPlanRevision, revision)
        if isinstance(revision, str)
        else revision
    )
    if isinstance(row, m.GenerationPlanRevision):
        return row.settings_json if isinstance(row.settings_json, dict) else {}
    return {}


def plan_is_reviewed(session, revision: Any) -> bool:
    """Whether this revision's wording is frozen by a review or adoption.

    A saved speech-plan review, a preparation made for review, or an adopted
    performance plan freezes the wording. A hand edit alone does not: it keeps
    its blocks, but it is still eligible for reviewed pronunciations and inline
    speech optimization.
    """
    revision_id = _revision_id(revision)
    if not revision_id:
        return False
    if session.get(m.SpeechPlanReview, revision_id) is not None:
        return True
    if _revision_settings(session, revision).get("_prepared_for_review"):
        return True
    return session.scalar(
        select(m.PerformancePlan.id)
        .where(
            m.PerformancePlan.plan_revision_id == revision_id,
            m.PerformancePlan.status == "adopted",
        )
        .limit(1)
    ) is not None


def plan_has_edits(session, revision: Any) -> bool:
    """Whether a person edited this revision or any of its blocks."""
    revision_id = _revision_id(revision)
    if not revision_id:
        return False
    row = (
        session.get(m.GenerationPlanRevision, revision)
        if isinstance(revision, str)
        else revision
    )
    if isinstance(row, m.GenerationPlanRevision) and written_by_an_edit(
        row.operation_json
    ):
        return True
    return session.scalar(
        select(m.GenerationSegment.id)
        .where(
            m.GenerationSegment.plan_revision_id == revision_id,
            m.GenerationSegment.revision > 1,
        )
        .limit(1)
    ) is not None


class PreparationSettingsChanged(ValueError):
    """An edited or reviewed plan cannot silently rebuild its blocks."""

    code = "speech_plan_settings_changed"

    def __init__(self, changed_fields: Sequence[str]) -> None:
        self.changed_fields = sorted(set(changed_fields))
        fields = ", ".join(self.changed_fields)
        super().__init__(
            "The text settings that decide the narration blocks changed since "
            f"this speech plan was prepared ({fields}). To keep the existing "
            "blocks, start with reuse_stages: ['prepare_text']; to prepare them "
            "again, start with rerun_stages: ['prepare_text'], which loses edits "
            "where the text changed."
        )

    @property
    def details(self) -> dict[str, Any]:
        return {
            "changed_settings": self.changed_fields,
            "reuse_stages": ["prepare_text"],
            "rerun_stages": ["prepare_text"],
        }


def settings_digest(settings: dict[str, Any]) -> str:
    """The hash an artifact registered with ``settings`` has."""
    return hashlib.sha256(
        json.dumps(
            settings,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    ).hexdigest()


def prepare_text_settings(sections: Mapping[str, Any]) -> dict[str, Any]:
    """Flattened settings a Prepare text stage would use from resolved sections."""
    settings: dict[str, Any] = {}
    for section in ("text", "audio"):
        settings.update(
            adapt_runtime_settings(section, dict(sections.get(section) or {}))
        )
    settings["_audiobook_tts_settings"] = deepcopy(dict(sections.get("tts") or {}))
    return settings


# Where a prepared text records the settings that decided its blocks.
PREPARATION_SETTINGS_KEY = "preparation_settings"


def narration_options(
    settings: Mapping[str, Any],
    captured_tts: Mapping[str, Any],
    budget: Mapping[str, Any],
    source_language: str,
    workflow_kind: str | None,
) -> dict[str, Any]:
    """The options the preprocessor cuts a narration text with."""
    text_defaults = BUILTIN_DEFAULTS["text"]
    return {
        "language": source_language,
        # Segmentation is intentionally provider-independent.  This
        # selects the shared multilingual sentence tokenizer only.
        "tts_service": "XTTS",
        "audiobook_preparation": workflow_kind == "audiobook",
        "audiobook_dialogue_flow": settings.get(
            "audiobook_dialogue_flow", text_defaults["audiobook_dialogue_flow"]
        ),
        "audiobook_sentence_packing": settings.get(
            "audiobook_sentence_packing",
            text_defaults["audiobook_sentence_packing"],
        ),
        "audiobook_sentence_packing_threshold": settings.get(
            "audiobook_sentence_packing_threshold",
            text_defaults["audiobook_sentence_packing_threshold"],
        ),
        "audiobook_dialogue_merge_allowed": not bool(captured_tts.get("casting_enabled")),
        # XTTS remains the tokenizer choice for language-aware
        # splitting; the captured provider budget controls only
        # the target length.
        "max_sentence_length": budget["target_chars"],
        "max_segment_words": budget.get("target_words"),
        "max_segment_tokenizer_bytes": budget.get("target_tokenizer_bytes"),
        "enable_sentence_appending": bool(
            settings.get(
                "enable_sentence_appending",
                text_defaults["enable_sentence_appending"],
            )
        ),
        "enable_nemo_normalization": bool(
            settings.get(
                "enable_nemo_normalization",
                text_defaults["enable_nemo_normalization"],
            )
        ),
        "remove_diacritics": bool(
            settings.get("remove_diacritics", text_defaults["remove_diacritics"])
        ),
        "remove_quotation_marks": bool(
            settings.get(
                "remove_quotation_marks",
                text_defaults["remove_quotation_marks"],
            )
        ),
        "normalize_all_caps": bool(
            settings.get("normalize_all_caps", text_defaults["normalize_all_caps"])
        ),
    }


def narration_preparation_settings(
    settings: Mapping[str, Any],
    captured_tts: Mapping[str, Any],
    budget: Mapping[str, Any],
    source_language: str,
    workflow_kind: str | None,
) -> dict[str, Any]:
    """The settings that decide which blocks Segment narration makes of a text.

    The preprocessor's options, and the settings the plan digest covers. Voice,
    model and service are not among them: they count only through the lengths
    they give a block. The value survives JSON, so a recorded one compares equal
    to a fresh one.
    """
    compared = {
        **_generation_segmentation_settings(dict(settings)),
        "clause_silence_ms": settings.get("clause_silence_ms"),
        **narration_options(settings, captured_tts, budget, source_language, workflow_kind),
    }
    # The options carry the budget's lengths; the rest of it explains them. The
    # service is always the same one.
    del compared["audiobook_chunk_budget"], compared["tts_service"]
    return json.loads(json.dumps(compared, default=str))


def prepare_text_flat_settings(
    flattened: Mapping[str, Any], tts_section: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Flattened Prepare text settings from a stage's resolved flat values."""
    captured = dict(tts_section or {})
    settings = {key: value for key, value in flattened.items() if key not in captured}
    settings["_audiobook_tts_settings"] = deepcopy(captured)
    return settings


def _recovered_run_settings(
    session, session_id: str, existing: Any
) -> dict[str, Any] | None:
    for candidate in session.scalars(
        select(m.GenerationPlanRevision.settings_json)
        .join(m.GenerationPlan, m.GenerationPlan.id == m.GenerationPlanRevision.plan_id)
        .where(
            m.GenerationPlan.session_id == session_id,
            m.GenerationPlanRevision.settings_json["_source_artifact_id"].as_string()
            == existing.id,
        )
        .order_by(m.GenerationPlanRevision.revision_number)
    ):
        run_settings = {
            key: value
            for key, value in candidate.items()
            if key != SPEAKER_PLAN_WAIVER_KEY and not key.startswith("_source_")
        }
        if settings_digest(run_settings) == existing.settings_hash:
            return run_settings
    return None


def preparation_settings_pair(
    session,
    session_id: str,
    settings: Mapping[str, Any],
    existing: Any,
    *,
    captured_tts: Mapping[str, Any] | None = None,
    language: str | None = None,
    workflow_kind: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """What a prepared text was cut with, and what a run would use today.

    ``None`` when the text has no record and no plan revision to recover it
    from, or when today's settings cannot be run.
    """
    record = session.get(m.SessionRecord, session_id)
    if record is None or existing is None:
        return None
    chosen_language = language or str(record.source_language or "auto")
    chosen_kind = workflow_kind or record.workflow_kind
    try:
        stored = (existing.metadata_json or {}).get(PREPARATION_SETTINGS_KEY)
        if isinstance(stored, dict):
            stored = {
                key: value
                for key, value in stored.items()
                if key not in {"enable_sentence_splitting", "disable_paragraph_detection"}
            }
        else:
            run_settings = _recovered_run_settings(session, session_id, existing)
            if run_settings is None:
                return None
            stored = narration_preparation_settings(
                run_settings,
                run_settings["_audiobook_tts_settings"],
                run_settings["_audiobook_chunk_budget"],
                chosen_language,
                chosen_kind,
            )
        captured = captured_tts if captured_tts is not None else settings.get("_audiobook_tts_settings")
        if not isinstance(captured, dict):
            return None
        # A run keeps the speech section apart from the text settings.
        text_settings = {
            key: value for key, value in settings.items() if key not in captured
        }
        current = narration_preparation_settings(
            text_settings,
            captured,
            audiobook_chunk_budget(text_settings, captured, chosen_language),
            chosen_language,
            chosen_kind,
        )
    except (KeyError, TypeError, ValueError):
        return None
    return stored, current


def changed_preparation_settings(
    session,
    session_id: str,
    settings: Mapping[str, Any],
    existing: Any,
    *,
    captured_tts: Mapping[str, Any] | None = None,
    language: str | None = None,
    workflow_kind: str | None = None,
) -> list[str] | None:
    """Keys of the block-deciding settings that differ, or ``None`` if unknown."""
    pair = preparation_settings_pair(
        session, session_id, settings, existing,
        captured_tts=captured_tts, language=language, workflow_kind=workflow_kind,
    )
    if pair is None:
        return None
    stored, current = pair
    return sorted(
        key
        for key in set(stored) | set(current)
        if stored.get(key) != current.get(key)
    )


def refuse_outdated_edited_plan(
    session,
    session_id: str,
    settings: Mapping[str, Any],
    *,
    reuse_stages: Sequence[str] = (),
    rerun_stages: Sequence[str] = (),
) -> None:
    """Refuse a start that would rebuild blocks of an edited or reviewed plan."""
    if "prepare_text" in reuse_stages or "prepare_text" in rerun_stages:
        return
    plan = session.scalar(
        select(m.GenerationPlan).where(m.GenerationPlan.session_id == session_id)
    )
    revision_id = plan.active_revision_id if plan else None
    revision = (
        session.get(m.GenerationPlanRevision, revision_id)
        if revision_id is not None
        else None
    )
    if revision is None or not (
        plan_is_reviewed(session, revision) or plan_has_edits(session, revision)
    ):
        return
    source_id = (revision.settings_json or {}).get("_source_artifact_id")
    source = session.get(m.Artifact, source_id) if source_id else None
    changed = (
        changed_preparation_settings(session, session_id, settings, source)
        if source is not None
        else None
    )
    if changed:
        raise PreparationSettingsChanged(changed)
