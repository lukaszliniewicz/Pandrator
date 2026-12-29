"""Revisioned outcome plans and their legacy workflow projection."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from sqlalchemy.orm import Session

from .access.contracts import ProjectAction
from .access.current_session_policy import require_current_session_access
from .database import Database
from .models import OutcomePlan, OutcomePlanHistory, SessionRecord, utcnow
from .settings_policy import RevisionConflict

WORKFLOW_INPUT_CONSUMERS = frozenset({"translation", "generation"})
SPEECH_OPTIMIZATION_KEYS = ("llm_tts_optimization", "llm_tts_document_optimization")


def outcome_includes(transformations: Mapping[str, Any], stage: str) -> bool:
    """Whether a saved outcome asks for 'correct' or 'translate'.

    The product stores the name of the stage; plans made by an assistant may hold the noun.
    """
    noun = {"correct": "correction", "translate": "translation"}[stage]
    return bool(transformations.get(stage) or transformations.get(noun))


def apply_outcome_to_settings(
    stage: str, settings: dict[str, Any], transformations: Mapping[str, Any]
) -> dict[str, Any]:
    """The settings a step of a run has once the saved outcome has had its say.

    A run and its plan both take them from here, so a plan names what the run calls.
    """
    if stage == "generate_audio":
        settings["llm_tts_optimization"] = bool(transformations.get("llm_tts_optimization"))
    return settings


def resolved_transformations(
    database: Database, session: Session, session_id: str, stored: dict[str, Any]
) -> dict[str, Any]:
    """Fill in speech optimization where a stored plan leaves it to the settings.

    ``None`` in a plan says that nobody chose: the text settings decide, now
    and after they change. ``False`` and ``True`` are choices.
    """
    value = dict(stored)
    undecided = [
        key for key in SPEECH_OPTIMIZATION_KEYS if key in value and value[key] is None
    ]
    if undecided:
        from .workspace_settings import WorkspaceSettingsService

        effective = WorkspaceSettingsService(database).get_in_session(
            session, session_id, "text"
        )["effective"]
        value.update({key: bool(effective.get(key)) for key in undecided})
    return value


def derive_legacy_outcome(record: SessionRecord) -> dict[str, Any]:
    included = set(record.included_stages_json or [])
    kind = record.workflow_kind
    return {
        "version": 1,
        "workflow_kind": kind,
        "focus": "custom" if record.workflow_preset == "custom" else "guided",
        "deliverables": {
            "audiobook": kind == "audiobook",
            "subtitles": kind == "subtitles" or "export" in included,
            "voiceover": kind == "voiceover" or "generate_audio" in included,
            "edited_media": kind == "media_edit",
        },
        "transformations": {
            "transcribe": "transcribe" in included,
            "media_edit": kind == "media_edit" or "edit_media" in included,
            "correct": "correct" in included,
            "translate": "translate" in included,
            "deterministic_normalization": True,
            "llm_tts_optimization": False,
            "llm_tts_document_optimization": False,
            "generate_audio": "generate_audio" in included or kind == "audiobook",
            "rvc": False,
        },
        "inputs": {
            "translation": "correction" if "correct" in included else "source",
            "generation": "translation"
            if "translate" in included
            else "correction"
            if "correct" in included
            else "source",
        },
        "export": {
            "audio": "generated" if kind in {"audiobook", "voiceover"} else "preserve",
            "subtitles": "translation" if "translate" in included else "source",
        },
    }


def remember_completed_translation_for_generation(
    session: Session, session_id: str
) -> bool:
    """Use a finished translation for speech when no input was chosen yet.

    A stored outcome plan is an explicit choice, even when it holds the old
    default, so it stays as it is. The new one chooses the input alone; speech
    optimization still follows the settings.
    """
    if session.get(OutcomePlan, session_id) is not None:
        return False
    record = session.get(SessionRecord, session_id)
    if record is None or record.workflow_kind != "voiceover":
        return False
    value = derive_legacy_outcome(record)
    inputs = dict(value.get("inputs") or {})
    inputs["generation"] = "translation"
    value["inputs"] = inputs
    value["transformations"].update(dict.fromkeys(SPEECH_OPTIMIZATION_KEYS))
    OutcomePlanService.update_in_session(
        session, session_id, 0, value, sync_session=False
    )
    return True


def resolve_workflow_inputs(
    record: SessionRecord, plan_value: dict[str, Any] | None
) -> dict[str, str]:
    """Project legacy defaults and stored input choices without persisting them."""
    stored_inputs = plan_value.get("inputs") if isinstance(plan_value, dict) else None
    stored_inputs = stored_inputs if isinstance(stored_inputs, dict) else {}
    defaults = derive_legacy_outcome(record).get("inputs", {})
    inputs: dict[str, str] = {}
    for consumer in sorted(WORKFLOW_INPUT_CONSUMERS):
        role = (
            str(stored_inputs.get(consumer) or defaults.get(consumer) or "source")
            .strip()
            .lower()
        )
        if role not in {"source", "correction", "translation"} and not (
            record.workflow_kind == "media_edit" and role == "media_edit"
        ):
            role = str(defaults.get(consumer) or "source").strip().lower()
        if record.workflow_kind == "media_edit" and role == "source":
            role = "media_edit"
        if consumer == "translation" and role == "translation":
            role = str(defaults.get(consumer) or "correction").strip().lower()
        inputs[consumer] = role
    return inputs


def resolve_pipeline(
    plan: dict[str, Any], *, source_requires_transcription: bool = False
) -> list[dict[str, str]]:
    kind = str(plan.get("workflow_kind") or "audiobook")
    transformations = plan.get("transformations")
    if not isinstance(transformations, dict):
        transformations = {}
    deliverables = plan.get("deliverables")
    if not isinstance(deliverables, dict):
        deliverables = {}
    stages: list[tuple[str, str]] = []
    if kind == "audiobook":
        stages.append(("clean_source", "Clean source"))
        stages.append(("prepare_text", "Segment narration"))
    elif source_requires_transcription or transformations.get("transcribe"):
        stages.append(("transcribe", "Transcribe"))
    if kind == "media_edit" or transformations.get("media_edit"):
        stages.append(("edit_media", "Review and render edit"))
    if transformations.get("correct"):
        stages.append(("correct", "Correct subtitles"))
    if transformations.get("translate"):
        stages.append(("translate", "Translate"))
    if transformations.get("llm_tts_document_optimization") or transformations.get(
        "llm_tts_optimization"
    ):
        timing = (
            "before generation"
            if transformations.get("llm_tts_document_optimization")
            else "while generating"
        )
        stages.append(("optimize_tts", f"Optimize for speech {timing}"))
    if (
        transformations.get("generate_audio")
        or deliverables.get("audiobook")
        or deliverables.get("voiceover")
    ):
        stages.append(("generate_audio", "Generate audio"))
    if any(bool(value) for value in deliverables.values()):
        stages.append(("export", "Export"))
    return [{"key": key, "title": title} for key, title in stages]


class OutcomePlanService:
    def __init__(self, database: Database):
        self.database = database

    def get(self, session_id: str) -> dict[str, Any]:
        with self.database.snapshot_session() as session:
            require_current_session_access(session, session_id, ProjectAction.READ)
            record = session.get(SessionRecord, session_id)
            if record is None:
                raise KeyError(session_id)
            plan = session.get(OutcomePlan, session_id)
            if plan is None:
                value = derive_legacy_outcome(record)
                value["transformations"].update(dict.fromkeys(SPEECH_OPTIMIZATION_KEYS))
                revision = 0
            else:
                value = deepcopy(plan.value_json)
                revision = plan.revision
            if isinstance(value.get("transformations"), dict):
                value["transformations"] = resolved_transformations(
                    self.database, session, session_id, value["transformations"]
                )
        return {
            "value": value,
            "revision": revision,
            "pipeline": resolve_pipeline(value),
        }

    def update(
        self, session_id: str, expected_revision: int, value: dict[str, Any]
    ) -> dict[str, Any]:
        with self.database.immediate_session() as session:
            require_current_session_access(session, session_id, ProjectAction.EDIT)
            result = self.update_in_session(
                session, session_id, expected_revision, value
            )
            revision = result["revision"]
        return {
            "value": result["value"],
            "revision": revision,
            "pipeline": result["pipeline"],
        }

    @staticmethod
    def update_in_session(
        session: Session,
        session_id: str,
        expected_revision: int,
        value: dict[str, Any],
        *,
        sync_session: bool = True,
        preserve_input_selections: bool = False,
    ) -> dict[str, Any]:
        """Persist in a caller-authorized transaction; public update guards EDIT.

        Internal session/setup/workflow commands authorize their own effect
        before calling this persistence leaf, including admitted job actors.
        """

        record = session.get(SessionRecord, session_id)
        if record is None:
            raise KeyError(session_id)
        plan = session.get(OutcomePlan, session_id)
        # First save compares with the same effective input defaults as get().
        # An absent stored plan is not an implicit correction-source choice.
        previous_value = deepcopy(plan.value_json) if plan is not None else derive_legacy_outcome(record)
        if plan is None:
            if expected_revision != 0:
                raise RevisionConflict(
                    "The workflow plan was created in another client."
                )
            plan = OutcomePlan(session_id=session_id, value_json=value, revision=1)
            session.add(plan)
        else:
            if expected_revision != plan.revision:
                raise RevisionConflict(
                    "The workflow plan changed in another client."
                )
            session.add(
                OutcomePlanHistory(
                    session_id=session_id,
                    value_json=plan.value_json,
                    revision=plan.revision,
                )
            )
            plan.value_json = value
            plan.revision += 1
            plan.updated_at = utcnow()
        previous_inputs = previous_value.get("inputs")
        if not isinstance(previous_inputs, dict):
            previous_inputs = {}
        next_inputs = value.get("inputs")
        if not isinstance(next_inputs, dict):
            next_inputs = {}
        if not preserve_input_selections and str(previous_inputs.get("translation") or "correction") != str(
            next_inputs.get("translation") or "correction"
        ):
            # The chosen translation and speech-optimized descendants may
            # belong to the other source branch. Preserve their immutable
            # history, but do not continue presenting that branch as the
            # selected/current workflow result.
            from .artifact_selection import clear_selection

            clear_selection(session, session_id, "translate")
        if sync_session:
            record.workflow_kind = str(
                value.get("workflow_kind") or record.workflow_kind
            )
            record.workflow_preset = "custom"
            pipeline_keys = {item["key"] for item in resolve_pipeline(value)}
            record.included_stages_json = [
                key
                for key in (
                    "transcribe",
                    "edit_media",
                    "correct",
                    "translate",
                    "optimize_tts",
                    "generate_audio",
                    "export",
                )
                if key in pipeline_keys
            ]
            record.revision += 1
            record.updated_at = utcnow()
        session.flush()
        return {
            "value": deepcopy(value),
            "revision": plan.revision,
            "pipeline": resolve_pipeline(value),
        }
