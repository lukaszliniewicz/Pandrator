"""Shared helpers for fast, isolated web tests."""

from __future__ import annotations

import atexit
import json
import shutil
import tempfile
import threading
from copy import deepcopy
from pathlib import Path

from sqlalchemy.exc import IntegrityError

from pandrator.runtime import DataPaths
from pandrator.web.accounts.commands import (
    AccountCommandError,
)
from pandrator.web.accounts.commands import (
    AccountCommands as _BaseAccountCommands,
)
from pandrator.web.db import models as m
from pandrator.web.db.database import upgrade_database
from pandrator.web.exports.output_assembly import OutputAssemblyService
from pandrator.web.generation.generation_service import GenerationService
from pandrator.web.repair.repair_admission import TimingRepairService
from pandrator.web.subtitles.subtitle_review import (
    SubtitleReviewService as _BaseSubtitleReviewService,
)

_TEMPLATE_DIRECTORY = tempfile.TemporaryDirectory(prefix="pandrator-web-test-schema-")
atexit.register(_TEMPLATE_DIRECTORY.cleanup)
_TEMPLATE_LOCK = threading.Lock()
_TEMPLATE_DATABASE: Path | None = None


def prepare_web_test_data_root(value: str | Path) -> DataPaths:
    """Create an isolated data root seeded from one migrated database template."""
    global _TEMPLATE_DATABASE

    paths = DataPaths.from_value(value).ensure()
    with _TEMPLATE_LOCK:
        if _TEMPLATE_DATABASE is None:
            template_paths = DataPaths.from_value(_TEMPLATE_DIRECTORY.name).ensure()
            upgrade_database(template_paths.database)
            _TEMPLATE_DATABASE = template_paths.database
        shutil.copy2(_TEMPLATE_DATABASE, paths.database)
    return paths


def narrow_stored_run(database, run_id: str, block_ids) -> dict:
    """Cut a stored run's per-block freezes to ``block_ids``, as a narrowed run.

    The cast ``segments`` and the performance ``annotations`` keep only those
    blocks, and each map names its scope, where the snapshot has them. Returns
    the snapshot as it was stored, so a test can put it back.
    """
    kept = {str(value) for value in block_ids}
    with database.immediate_session() as session:
        run = session.get_one(m.GenerationRun, run_id)
        original = deepcopy(run.settings_snapshot_json)
        cut = deepcopy(original)
        for key, entries in (
            ("generation_control_snapshot", "segments"),
            ("performance_snapshot", "annotations"),
        ):
            frozen = cut.get(key)
            if not isinstance(frozen, dict):
                continue
            frozen[entries] = {
                block: value
                for block, value in (frozen.get(entries) or {}).items()
                if block in kept
            }
            frozen["scope"] = sorted(kept)
        run.settings_snapshot_json = cut
    return original


def place_test_sounds(
    database, session_id: str, revision_id: str, anchors, artifact_id: str | None = None
) -> list[str]:
    """Give the project a sound plan with one bell per anchor; return the cue IDs.

    ``artifact_id`` is a second of audio registered as a sound, for a test that
    mixes it; without one the bell has no file.
    """
    from pandrator.web.projects.identity import initial_personal_workspace
    from pandrator.web.sounds.sound_project_commands import new_cue, write_version

    with database.immediate_session() as session:
        artifact = session.get(m.Artifact, artifact_id) if artifact_id else None
        if artifact is None:
            artifact = m.Artifact(
                workspace_id=initial_personal_workspace(session).id,
                kind="audio",
                role="sound.original",
                relative_path="bell.wav",
                content_hash="bell",
            )
            session.add(artifact)
            session.flush()
        variant = m.SoundVariant(
            workspace_id=artifact.workspace_id,
            artifact_id=artifact.id,
            state="ready",
            duration_seconds=1.0,
            provenance_json={"display_name": "Station bell"},
        )
        session.add(variant)
        session.flush()
        cues = [
            new_cue(variant.id, anchor, {"mode": "overlay"}, True, "ready") for anchor in anchors
        ]
        write_version(session, session_id, None, revision_id, cues)
        return [cue["logical_id"] for cue in cues]


def placed_test_sounds(database, session_id: str, cue_ids) -> list[tuple[str, str | None]]:
    """Each cue's status and block, after checking that the plans agree."""
    from pandrator.web.sounds.sound_project_commands import latest_cues
    from pandrator.web.sounds.sound_project_queries import current_header

    with database.snapshot_session() as session:
        _record, sounds, active = current_header(session, session_id)
        assert sounds is not None and sounds.speech_plan_revision_id == active
        cues = {cue["logical_id"]: cue for cue in latest_cues(session, sounds)}
        assert set(cues) == set(cue_ids)
        return [
            (cues[key]["placement_status"], cues[key]["anchor_json"].get("segment_id"))
            for key in cue_ids
        ]


def append_job_log(queue, job_id, message, *, level="INFO", logger="", trace=""):
    with queue.database.session() as session:
        queue._event(
            session,
            job_id,
            "job.log",
            {
                "level": str(level or "INFO").upper(),
                "message": str(message),
                "logger": str(logger or ""),
                **({"trace": str(trace)} if trace else {}),
            },
        )


def latest_event_id(database) -> int:
    from sqlalchemy import func, select

    with database.snapshot_session() as session:
        return int(session.scalar(select(func.max(m.JobEvent.id))) or 0)


def waiting_for_jobs(queue, records):
    with queue.database.session() as session:
        return queue.waiting_for_jobs_in_session(session, records)


def prepare_agent_resume(store, run_id):
    with store.database.immediate_session() as session:
        run, job = store.prepare_resume_in_session(session, run_id)
        session.expunge(run)
        session.expunge(job)
        return run, job


def save_review(
    service,
    session_id,
    stage,
    expected_revision,
    values,
    *,
    dry_run=False,
    source_artifact_id=None,
    expected_source_hash=None,
    db_session=None,
    published_paths=None,
    attribution=None,
    reviewed_override=None,
    _prepared_canonical=None,
    _prepared_composition_settings=None,
    _prepared_composition_hash=None,
):
    from pandrator.web.subtitles.subtitle_review import (
        _SessionContext,
        cleanup_review_publications,
    )

    prepared = service.prepare_review(
        session_id,
        stage,
        expected_revision,
        values,
        dry_run=dry_run,
        source_artifact_id=source_artifact_id,
        expected_source_hash=expected_source_hash,
        db_session=db_session,
        attribution=attribution,
        reviewed_override=reviewed_override,
        _prepared_canonical=_prepared_canonical,
        _prepared_composition_settings=_prepared_composition_settings,
        _prepared_composition_hash=_prepared_composition_hash,
    )
    if isinstance(prepared, dict):
        return prepared
    owned_paths = []
    try:
        with (
            service.database.immediate_session()
            if db_session is None
            else _SessionContext(db_session)
        ) as session:
            result = service.publish_prepared_review_in_session(session, prepared, owned_paths)
        if published_paths is not None:
            published_paths.extend(owned_paths)
        return result
    except BaseException:
        cleanup_review_publications(owned_paths)
        raise
    finally:
        prepared.cleanup()


def save_passage_review(
    service,
    session_id,
    stage,
    expected_revision,
    values,
    *,
    dry_run=False,
    source_artifact_id,
    expected_source_hash,
    expected_composition_hash,
    attribution=None,
    reviewed_override=None,
):
    from pandrator.web.subtitles.subtitle_review import cleanup_review_publications

    prepared = service.prepare_passage_review(
        session_id,
        stage,
        expected_revision,
        values,
        dry_run=dry_run,
        source_artifact_id=source_artifact_id,
        expected_source_hash=expected_source_hash,
        expected_composition_hash=expected_composition_hash,
        attribution=attribution,
        reviewed_override=reviewed_override,
    )
    if isinstance(prepared, dict):
        return prepared
    paths = []
    try:
        with service.database.immediate_session() as session:
            return service.publish_prepared_review_in_session(session, prepared, paths)
    except BaseException:
        cleanup_review_publications(paths)
        raise
    finally:
        prepared.cleanup()


class SubtitleReviewService(_BaseSubtitleReviewService):
    def save_review(
        self,
        session_id,
        stage,
        expected_revision,
        values,
        *,
        dry_run=False,
        source_artifact_id=None,
        expected_source_hash=None,
        db_session=None,
        published_paths=None,
        attribution=None,
        reviewed_override=None,
        _prepared_canonical=None,
        _prepared_composition_settings=None,
        _prepared_composition_hash=None,
    ):
        return save_review(
            self,
            session_id,
            stage,
            expected_revision,
            values,
            dry_run=dry_run,
            source_artifact_id=source_artifact_id,
            expected_source_hash=expected_source_hash,
            db_session=db_session,
            published_paths=published_paths,
            attribution=attribution,
            reviewed_override=reviewed_override,
            _prepared_canonical=_prepared_canonical,
            _prepared_composition_settings=_prepared_composition_settings,
            _prepared_composition_hash=_prepared_composition_hash,
        )

    def save_passage_review(
        self,
        session_id,
        stage,
        expected_revision,
        values,
        *,
        dry_run=False,
        source_artifact_id,
        expected_source_hash,
        expected_composition_hash,
        attribution=None,
        reviewed_override=None,
    ):
        return save_passage_review(
            self,
            session_id,
            stage,
            expected_revision,
            values,
            dry_run=dry_run,
            source_artifact_id=source_artifact_id,
            expected_source_hash=expected_source_hash,
            expected_composition_hash=expected_composition_hash,
            attribution=attribution,
            reviewed_override=reviewed_override,
        )


class AccountCommands(_BaseAccountCommands):
    def list_users(self, actor):
        with self.database.immediate_session() as session:
            return self.list_users_in_session(session, actor)

    def create_user(self, actor, *, login_name, display_name, role="user"):
        try:
            with self.database.immediate_session() as session:
                return self.create_user_in_session(
                    session,
                    actor,
                    login_name=login_name,
                    display_name=display_name,
                    role=role,
                )
        except IntegrityError:
            raise AccountCommandError(
                "login_name_taken", "That login name is already in use.", 409
            ) from None

    def update_user(
        self,
        actor,
        target_user_id,
        *,
        expected_auth_revision,
        display_name=None,
        role=None,
        is_active=None,
    ):
        with self.database.immediate_session() as session:
            return self.update_user_in_session(
                session,
                actor,
                target_user_id,
                expected_auth_revision=expected_auth_revision,
                display_name=display_name,
                role=role,
                is_active=is_active,
            )

    def issue_password_reset(
        self, actor, target_user_id, *, expected_auth_revision, ttl_seconds=1800
    ):
        with self.database.immediate_session() as session:
            return self.issue_password_reset_in_session(
                session,
                actor,
                target_user_id,
                expected_auth_revision=expected_auth_revision,
                ttl_seconds=ttl_seconds,
            )


def import_sound(services_or_domain, path, display_name, *, workspace_id=None):
    from pandrator.web.sounds import sound_imports

    owner = services_or_domain.sounds
    prepared = sound_imports.prepare_import(owner.paths, owner.artifacts, path, display_name)
    try:
        with owner.database.immediate_session() as session:
            return sound_imports.import_in_session(
                session,
                owner.paths,
                owner.artifacts,
                prepared,
                workspace_id=workspace_id,
            )
    finally:
        sound_imports.cleanup_prepared_import(prepared)


def kept_speech_plan(messages):
    """The planner's answer that leaves the text as it is."""
    user = next(row["content"] for row in messages if row["role"] == "user")
    payload = json.loads(user[user.index("{") :])
    case = payload.get("case", payload)
    return json.dumps(
        {
            "case_id": case["case_id"],
            **(
                {"speech_template": case["protected_speech_template"]}
                if "protected_speech_template" in case
                else {}
            ),
            "decisions": [
                {"span_id": row["id"], "action": "keep", "confidence": "high"}
                for row in case.get("unresolved_candidates", [])
            ],
            "discoveries": [],
            "prosody": [],
        }
    )


def assemblies_of(generation: GenerationService) -> OutputAssemblyService:
    """The orders for finished audio beside a generation service made by hand."""
    return OutputAssemblyService(
        generation.database, generation.jobs, generation.settings, generation.artifacts
    )


def timing_repairs_of(generation: GenerationService) -> TimingRepairService:
    """The orders for timing repairs beside a generation service made by hand."""
    return TimingRepairService(
        generation.database, generation.jobs, generation.settings, generation.artifacts
    )


def usage_summary(events) -> dict:
    """Plain Python reference sum of usage events, for comparing with SQL."""

    from collections import defaultdict

    unique = {event.id: event for event in events}.values()
    total = 0.0
    priced_count = 0
    commercial = False
    unpriced_commercial = False
    estimated = False
    input_tokens = 0
    cached_input_tokens = 0
    output_tokens = 0
    model_ids: set[str] = set()
    stages: dict[str, dict] = defaultdict(
        lambda: {
            "cost_usd": 0.0,
            "event_count": 0,
            "priced_event_count": 0,
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
        }
    )
    event_count = 0
    for event in unique:
        event_count += 1
        raw = event.raw_usage_json if isinstance(event.raw_usage_json, dict) else {}
        event_is_commercial = bool(raw.get("commercial"))
        commercial = commercial or event_is_commercial
        unpriced_commercial = unpriced_commercial or (
            event_is_commercial and event.cost_usd is None
        )
        estimated = estimated or bool(raw.get("estimated"))
        stage = str(event.stage or "other")
        event_input = int(event.input_tokens or 0)
        event_cached = int(event.cached_input_tokens or 0)
        event_output = int(event.output_tokens or 0)
        input_tokens += event_input
        cached_input_tokens += event_cached
        output_tokens += event_output
        if str(event.model_id or "").strip():
            model_ids.add(str(event.model_id))
        stages[stage]["event_count"] += 1
        stages[stage]["input_tokens"] += event_input
        stages[stage]["cached_input_tokens"] += event_cached
        stages[stage]["output_tokens"] += event_output
        if event.cost_usd is not None:
            cost = float(event.cost_usd)
            total += cost
            priced_count += 1
            stages[stage]["cost_usd"] += cost
            stages[stage]["priced_event_count"] += 1
    return {
        "total_cost_usd": total if priced_count else None,
        "event_count": event_count,
        "priced_event_count": priced_count,
        "has_unpriced_usage": unpriced_commercial,
        "commercial": commercial,
        "estimated": estimated,
        "input_tokens": input_tokens,
        "cached_input_tokens": cached_input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        "model_ids": sorted(model_ids),
        "stages": [{"stage": stage, **values} for stage, values in sorted(stages.items())],
    }
