"""What a continuation has finished, kept with its job.

A job that has to wait for disk space, or whose worker ended, is claimed again from the
beginning. Without a record it would translate and speak everything once more, every
minute while a disk is full, and pay for it each time.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..artifacts.artifact_selection import selected_artifacts
from ..db.database import Database
from ..db.models import GenerationPlan, GenerationRun, Job
from ..jobs.job_lease_fence import require_job_lease
from ..plans.speech_plan_context import plan_signature

_EVIDENCE = "finished_stages"


@dataclass
class FinishedStages:
    """The results of the finished stages, and what each was made from."""

    database: Database
    job_id: str | None
    redact: Callable[[Any], Any]
    #: One result for each stage, in order: what the job returns in the end.
    results: list[dict[str, Any]] = field(default_factory=list)
    evidence: dict[str, dict[str, Any]] = field(default_factory=dict)
    earlier: dict[str, dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def of(
        cls, database: Database, payload: dict[str, Any], redact: Callable[[Any], Any]
    ) -> FinishedStages:
        job_id = str(payload.get("_job_id") or "") or None
        saved: Any = None
        if job_id is not None:
            with database.snapshot_session() as session:
                saved = session.scalar(select(Job.result_json).where(Job.id == job_id))
        evidence = saved.get(_EVIDENCE) if isinstance(saved, dict) else None
        if not isinstance(evidence, dict):
            return cls(database, job_id, redact)
        earlier = {item["stage"]: item for item in saved["artifacts"]}
        return cls(database, job_id, redact, evidence=evidence, earlier=earlier)

    def speech_plan_revision(self) -> str:
        """The plan that the last stage which changes it has left behind."""
        kept = [str(item.get("speech_plan_revision_id") or "") for item in self.evidence.values()]
        return next(filter(None, reversed(kept)), "")

    def take_over(self, stage: str) -> dict[str, Any] | None:
        """Keep the result of an earlier claim that still stands."""
        result = self.earlier.pop(stage, None)
        if result is not None:
            self.results.append(result)
        return result

    def still_stands(self, session_id: str, stage: str, made_from: dict[str, Any]) -> bool:
        """Whether an earlier claim finished a stage with this input and these settings."""
        result, evidence = self.earlier.get(stage), self.evidence.get(stage)
        if result is None or evidence is None or evidence["made_from"] != made_from:
            return False
        with self.database.snapshot_session() as session:
            if stage == "generate_audio":
                speech = _speech(session, result)
                return speech is not None and speech == evidence["speech"]
            made = selected_artifacts(session, session_id).get(stage)
            return made is not None and made.id == result.get("artifact_id")

    def add(self, stage: str, result: dict[str, Any], made_from: dict[str, Any]) -> None:
        """Record a stage that this claim has finished."""
        self.earlier.pop(stage, None)
        self.results.append({"stage": stage, **result})
        if self.job_id is None:
            return
        with self.database.immediate_session() as session:
            require_job_lease(session)
            job = session.get_one(Job, self.job_id)
            self.evidence = {
                **self.evidence,
                stage: {
                    "made_from": made_from,
                    "speech": _speech(session, result) if stage == "generate_audio" else None,
                    "speech_plan_revision_id": _plan_left_behind(session, stage, result),
                },
            }
            job.result_json = self.redact({"artifacts": self.results, _EVIDENCE: self.evidence})


def _plan_left_behind(session: Session, stage: str, result: dict[str, Any]) -> str | None:
    """The plan a stage stored, not the active one: an edit since then still counts."""
    if stage == "prepare_text":
        return result.get("generation_plan_revision_id")
    if stage != "generate_audio":
        return None
    run = session.get(GenerationRun, str(result.get("generation_run_id") or ""))
    return run.plan_revision_id if run is not None else None


def _speech(session: Session, result: dict[str, Any]) -> str | None:
    """What a finished voiceover says and with which voices; nothing if it is not the plan's."""
    run = session.get(GenerationRun, str(result.get("generation_run_id") or ""))
    if run is None or run.status not in {"completed", "partial"}:
        return None
    active = session.scalar(
        select(GenerationPlan.active_revision_id).where(GenerationPlan.session_id == run.session_id)
    )
    if active != run.plan_revision_id:
        return None
    return plan_signature(session, run.plan_revision_id)
