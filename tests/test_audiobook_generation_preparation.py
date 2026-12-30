"""Disposable integration coverage for explicit automatic narration prerequisites."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, update

from pandrator.web.access.contracts import AccessDenied
from pandrator.web.accounts.auth import AuthService
from pandrator.web.accounts.execution_actor import UserActor, execution_actor_scope
from pandrator.web.accounts.identity import initial_personal_workspace
from pandrator.web.artifacts.artifact_selection import choose_artifact
from pandrator.web.artifacts.artifacts import ArtifactService
from pandrator.web.cast import plan_blocks
from pandrator.web.db import models as m
from pandrator.web.db.database import Database
from pandrator.web.generation.audiobook_generation_preparation import (
    GUARD_KEY,
    prepare_audiobook_generation,
)
from pandrator.web.generation.audiobook_setup import preview_audiobook_segmentation
from pandrator.web.generation.generation_service import GenerationService
from pandrator.web.jobs.jobs import JobQueue
from pandrator.web.plans.generation_audio_identity import IDENTITY_KEY, AudioIdentityContext
from pandrator.web.plans.speech_plan_context import plan_signature
from pandrator.web.plans.speech_plan_workspace import selected_text, speech_plan_status
from pandrator.web.projects.artifact_identity import resolve_artifact_ownership
from pandrator.web.sessions.sessions import SessionService
from pandrator.web.settings.connection_fields import HostFieldRefused
from pandrator.web.settings.settings_policy import RevisionConflict
from pandrator.web.settings.workspace_settings import WorkspaceSettingsService
from pandrator.web.sounds.sound_project_models import ProjectSoundCue, ProjectSoundPlan
from pandrator.web.workflow.rerun_audio_impact import stage_audio_impact
from pandrator.web.workflow.workflow_handlers import WorkflowHandlers
from pandrator.web.workflow.workflows import WorkflowService
from tests.web_test_support import prepare_web_test_data_root

QWEN = "qwen3_tts_1_7b_base_q8_0"
BREEZE = "breeze_tts_2_q8_0"
VOX = "voxcpm2_q8_0"


@pytest.fixture
def case(tmp_path, monkeypatch):
    # Stub only boundary prediction; production preprocessing, budgets and model
    # metadata still determine every resulting block.
    monkeypatch.setattr(
        "pandrator.logic.sentence_segmenter.split_text",
        lambda text: re.split(r"(?<=[.!?])\s+", text),
    )
    paths = prepare_web_test_data_root(tmp_path)
    database = Database(paths.database)
    sessions = SessionService(database)
    record = sessions.create("Automatic refresh", source_language="en")
    artifacts = ArtifactService(database, paths)
    settings = WorkspaceSettingsService(database)
    settings.update(
        record.id,
        "text",
        0,
        {
            "enable_nemo_normalization": False,
            "normalize_all_caps": False,
            "audiobook_chunking": "model",
        },
    )
    settings.update(record.id, "tts", 0, {"service": "audio_cpp", "model": QWEN})
    directory = paths.sessions / record.storage_key
    directory.mkdir(parents=True, exist_ok=True)
    source_path = directory / "clean.txt"
    source_path.write_text(
        "A careful narrator describes the village and the river beyond the old stone bridge. " * 60
    )
    source = artifacts.register(source_path, kind="text", role="clean_text", session_id=record.id)
    jobs = JobQueue(database)
    handlers = WorkflowHandlers(database, paths)
    services = SimpleNamespace(
        database=database,
        workspace_settings=settings,
        jobs=jobs,
        workflows=WorkflowService(database, jobs),
        workflow_handlers=handlers,
    )
    initial = services.workflows.resolve_stage(record.id, "prepare_text")
    result = handlers.prepare_text(initial.payload, lambda *_: None, threading.Event())
    fixture = SimpleNamespace(
        services=services,
        database=database,
        settings=settings,
        jobs=jobs,
        handlers=handlers,
        record=record,
        source=source,
        source_path=source_path,
        revision_id=result["generation_plan_revision_id"],
        initial_result=result,
    )
    yield fixture
    database.dispose()


def switch(case, model):
    current = case.settings.get(case.record.id, "tts")
    case.settings.update(
        case.record.id,
        "tts",
        current["revision"],
        {
            "service": "audio_cpp",
            "model": model,
        },
    )


def prepare(case, **fields):
    return prepare_audiobook_generation(
        case.services,
        case.record.id,
        speech_plan_revision_id=case.revision_id,
        **fields,
    )


def execute(case, response):
    with case.database.session() as unit:
        job = unit.get(m.Job, response["job_id"])
        payload = json.loads(json.dumps(job.payload_json))
        assert job.kind == "text.prepare"
        assert job.resource_keys_json == [f"session:{case.record.id}"]
    result = case.handlers.prepare_text(payload, lambda *_: None, threading.Event())
    with case.database.immediate_session() as unit:
        unit.get(m.Job, response["job_id"]).status = "completed"
    return result


def state(case):
    with case.database.session() as unit:
        plan = unit.scalar(
            select(m.GenerationPlan).where(m.GenerationPlan.session_id == case.record.id)
        )
        return {
            "active": plan.active_revision_id,
            "revisions": unit.scalar(select(func.count()).select_from(m.GenerationPlanRevision)),
            "artifacts": unit.scalar(select(func.count()).select_from(m.Artifact)),
            "jobs": unit.scalar(select(func.count()).select_from(m.Job)),
            "settings": [
                (row.section, row.revision, row.value_json)
                for row in unit.scalars(select(m.SessionSetting))
            ],
        }


def test_preparing_narration_again_keeps_the_unchanged_blocks(case):
    current = case.settings.get(case.record.id, "text")
    case.settings.patch(
        case.record.id,
        "text",
        current["revision"],
        {"audiobook_chunking": "manual", "max_sentence_length": 74},
    )
    first_text = (
        "The first passage describes the quiet river beside the old mill. "
        "The second passage turns to the miller and his long working day. "
        "The third passage closes with the village asleep under a clear sky."
    )
    second_text = first_text.replace(
        "The second passage turns to the miller and his long working day.",
        "The second passage now follows the miller through a stormy night.",
    )
    assert first_text != second_text
    directory = case.source_path.parent
    payload = case.services.workflows.resolve_stage(case.record.id, "prepare_text").payload

    def run(name, text):
        path = directory / name
        path.write_text(text, encoding="utf-8")
        artifact = case.handlers.artifacts.register(
            path, kind="text", role="clean_text", session_id=case.record.id
        )
        result = case.handlers.prepare_text(
            {**payload, "source_artifact_id": artifact.id},
            lambda *_: None,
            threading.Event(),
        )
        with case.database.session() as unit:
            blocks = list(
                unit.scalars(
                    select(m.GenerationSegment)
                    .where(
                        m.GenerationSegment.plan_revision_id
                        == result["generation_plan_revision_id"]
                    )
                    .order_by(m.GenerationSegment.ordinal)
                )
            )
        return result, blocks

    first, first_blocks = run("first.txt", first_text)
    assert len(first_blocks) == 3
    with case.database.session() as unit:
        plan_blocks.block_by_id(unit, first_blocks[0].id).status = "completed"
        unit.add(
            m.AudioTake(
                generation_segment_id=first_blocks[0].id,
                kind="tts",
                status="completed",
                is_active=True,
            )
        )
    second, second_blocks = run("second.txt", second_text)
    assert second["generation_plan_revision_id"] != first["generation_plan_revision_id"]
    assert [block.id for block in second_blocks] == [
        first_blocks[0].id,
        second_blocks[1].id,
        first_blocks[2].id,
    ]
    assert second_blocks[1].id != first_blocks[1].id
    with case.database.session() as unit:
        assert plan_blocks.block_by_id(unit, first_blocks[0].id).status == "completed"
        assert unit.scalar(
            select(m.AudioTake.id).where(m.AudioTake.generation_segment_id == first_blocks[0].id)
        )


def _stamp_blocks(case, blocks):
    """Give every block a completed take with a real artifact and file."""
    takes = {}
    with case.database.session() as unit:
        snapshot, _ = case.services.workspace_settings.resolve_in_session(unit, case.record.id)
        context = AudioIdentityContext(unit, snapshot)
        ownership = resolve_artifact_ownership(unit, session_id=case.record.id)
        for block in blocks:
            segment = plan_blocks.block_by_id(unit, block.id)
            identity = context.for_segment(segment)
            relative_path = f"artifacts/audio-{uuid.uuid4().hex}.wav"
            path = case.handlers.paths.root / relative_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fixture audio bytes")
            artifact = m.Artifact(
                workspace_id=ownership.workspace_id,
                project_id=ownership.project_id,
                session_id=case.record.id,
                kind="audio",
                role="tts",
                relative_path=relative_path,
                mime_type="audio/wav",
                state="current",
                metadata_json={
                    IDENTITY_KEY: identity,
                    "synthesized_text": segment.optimized_text or segment.text,
                },
            )
            unit.add(artifact)
            unit.flush()
            take = m.AudioTake(
                generation_segment_id=segment.id,
                artifact_id=artifact.id,
                kind="tts",
                status="completed",
                settings_hash=identity["settings_hash"],
                duration_ms=1000,
                is_active=True,
            )
            unit.add(take)
            unit.flush()
            segment.status = "completed"
            takes[segment.id] = take.id
    return takes


def _plan_blocks(case, revision_id):
    with case.database.session() as unit:
        return list(
            unit.scalars(
                select(m.GenerationSegment)
                .where(m.GenerationSegment.plan_revision_id == revision_id)
                .order_by(m.GenerationSegment.ordinal)
            )
        )


def test_preparing_narration_again_with_another_pause_keeps_the_audio(case):
    # The same three sentences again, each ending a paragraph, stored with a
    # longer paragraph pause and no other change: every block is written again,
    # with its words as they were.
    current = case.settings.get(case.record.id, "text")
    case.settings.patch(
        case.record.id,
        "text",
        current["revision"],
        {"audiobook_chunking": "manual", "max_sentence_length": 74},
    )
    text = (
        "The first passage describes the quiet river beside the old mill.\n\n"
        "The second passage turns to the miller and his long working day.\n\n"
        "The third passage closes with the village asleep under a clear sky.\n"
    )
    directory = case.source_path.parent

    def run(payload, name):
        path = directory / name
        path.write_text(text, encoding="utf-8")
        artifact = case.handlers.artifacts.register(
            path, kind="text", role="clean_text", session_id=case.record.id
        )
        return case.handlers.prepare_text(
            {**payload, "source_artifact_id": artifact.id},
            lambda *_: None,
            threading.Event(),
        )

    payload = case.services.workflows.resolve_stage(case.record.id, "prepare_text").payload
    first = run(payload, "first-pause.txt")
    first_blocks = _plan_blocks(case, first["generation_plan_revision_id"])
    assert len(first_blocks) == 3
    take_ids = _stamp_blocks(case, first_blocks)

    audio = case.settings.get(case.record.id, "audio")
    case.settings.patch(
        case.record.id,
        "audio",
        audio["revision"],
        {"paragraph_silence_ms": 800},
    )
    payload = case.services.workflows.resolve_stage(case.record.id, "prepare_text").payload
    second = run(payload, "second-pause.txt")
    second_blocks = _plan_blocks(case, second["generation_plan_revision_id"])

    assert second["generation_plan_revision_id"] != first["generation_plan_revision_id"]
    # Every block is new, because its stored pause changed.
    assert {block.id for block in second_blocks}.isdisjoint({block.id for block in first_blocks})
    assert len(second_blocks) == len(first_blocks)
    assert second["audio_reuse"]["reused_audio_count"] == len(second_blocks)
    assert second["audio_reuse"]["new_audio_needed_count"] == 0
    with case.database.session() as unit:
        for old_block, new_block in zip(first_blocks, second_blocks, strict=True):
            assert (
                unit.get(m.GenerationSegment, (new_block.plan_revision_id, new_block.id)).status
                == "completed"
            )
            takes = list(
                unit.scalars(
                    select(m.AudioTake).where(m.AudioTake.generation_segment_id == new_block.id)
                )
            )
            assert len(takes) == 1
            assert takes[0].parent_take_id == take_ids[old_block.id]


def test_the_count_before_a_rerun_covers_the_audio_the_run_loses(case):
    def count():
        with closing(sqlite3.connect(case.handlers.paths.database)) as connection:
            before = list(connection.iterdump())
            impact = stage_audio_impact(
                case.services.workflows, case.handlers, case.record.id, "prepare_text"
            )
            assert list(connection.iterdump()) == before
        return impact

    def run():
        payload = case.services.workflows.resolve_stage(case.record.id, "prepare_text").payload
        return case.handlers.prepare_text(payload, lambda *_: None, threading.Event())

    def active_blocks():
        return _plan_blocks(case, state(case)["active"])

    def counted(with_audio, losing, same_words):
        return {
            "available": True,
            "blocks_with_audio": with_audio,
            "blocks_losing_audio": losing,
            "blocks_same_words": same_words,
        }

    current = case.settings.get(case.record.id, "text")
    case.settings.patch(
        case.record.id,
        "text",
        current["revision"],
        {"audiobook_chunking": "manual", "max_sentence_length": 74},
    )
    lines = [
        "The first passage describes the quiet river beside the old mill.",
        "The second passage turns to the miller and his long working day.",
        "The third passage goes back to the bridge that crosses the river.",
        "The fourth passage closes with the village asleep under the stars.",
    ]
    case.source_path.write_text("\n\n".join(lines), encoding="utf-8")
    run()
    assert [block.text for block in active_blocks()] == lines
    assert count() == counted(0, 0, 0)

    # A reviewed spoken form and a manual pause stay with their blocks.
    generation = GenerationService(case.database, case.jobs, case.settings)
    spoken, paused, *_ = active_blocks()
    generation.update_segment(
        spoken.id, spoken.revision, {"optimized_text": "The first passage, spoken."}
    )
    generation.update_segment(paused.id, paused.revision, {"silence_after_ms": 2000})
    # The last block has no audio to lose.
    _stamp_blocks(case, active_blocks()[:3])
    assert count() == counted(3, 0, 0)
    # Another paragraph pause writes the blocks again with the words they had.
    current = case.settings.get(case.record.id, "audio")
    case.settings.patch(case.record.id, "audio", current["revision"], {"paragraph_silence_ms": 800})
    assert count() == counted(3, 2, 2)
    # Voice-converted audio is lost as well, and is not taken over afterwards,
    # also when it replaced a plain take that is still there.
    with case.database.session() as unit:
        unit.execute(update(m.AudioTake).values(is_active=False))
        unit.commit()
    assert count() == counted(0, 0, 0)
    _stamp_blocks(case, active_blocks()[:3])
    for kind, same_words in (("rvc", 0), ("tts_rvc", 0), ("tts", 2)):
        with case.database.session() as unit:
            unit.execute(update(m.AudioTake).where(m.AudioTake.is_active).values(kind=kind))
            unit.commit()
        assert count() == counted(3, 2, same_words)

    lines[2] = "The third passage now follows a stranger across the bridge."
    lines[3] = "The fourth passage closes with the village awake all night."
    case.source_path.write_text("\n\n".join(lines), encoding="utf-8")
    assert count() == counted(3, 2, 1)
    run()
    assert [block.status for block in active_blocks()] == [
        "completed",
        "completed",
        "ready",
        "ready",
    ]

    case.source_path.write_bytes(b"\xff\xfe\x00\x80")
    assert count() == {
        "available": False,
        "reason": "The cleaned text file could not be read.",
    }


def test_overlapping_audio_counts_cut_the_text_once(case, monkeypatch):
    joined = threading.Event()
    cuts = []

    class WatchedFuture(Future):
        def result(self, timeout=None):
            if not self.done():
                joined.set()
            return super().result(timeout)

    def split(text):
        # The first count goes on once the second one waits for it.
        cuts.append(joined.wait(30))
        return re.split(r"(?<=[.!?])\s+", text)

    monkeypatch.setattr("pandrator.web.workflow.rerun_audio_impact.Future", WatchedFuture)
    _stamp_blocks(case, _plan_blocks(case, case.revision_id))
    # A changed text, so that no cached answer replaces the cut.
    case.source_path.write_text("Another narrator describes the village. " * 3, encoding="utf-8")
    monkeypatch.setattr("pandrator.logic.sentence_segmenter.split_text", split)

    def count():
        return stage_audio_impact(
            case.services.workflows, case.handlers, case.record.id, "prepare_text"
        )

    with ThreadPoolExecutor(2) as pool:
        first, second = [task.result(60) for task in (pool.submit(count), pool.submit(count))]
    assert first == second
    assert first["available"] is True
    assert first["blocks_losing_audio"] == first["blocks_with_audio"] > 0
    assert cuts == [True]


def test_a_prepared_text_is_compared_by_the_settings_it_was_cut_with(case, monkeypatch):
    def freshness():
        entries = case.handlers.prerequisite_freshness(case.record.id, "generate_audio")
        entry = next(item for item in entries if item["stage"] == "prepare_text")
        return entry["reasons"], entry["stored"], entry["current"]

    def patch(section, **values):
        current = case.settings.get(case.record.id, section)
        case.settings.patch(case.record.id, section, current["revision"], values)

    def rewrite(**fields):
        with case.database.immediate_session() as unit:
            artifact = unit.get(m.Artifact, case.initial_result["artifact_id"])
            for name, value in fields.items():
                setattr(artifact, name, value)

    def check():
        assert freshness()[0] == []
        # Another voice does not change the blocks; another model's limit does.
        patch("tts", speed=1.1)
        assert freshness()[0] == []
        switch(case, BREEZE)
        assert freshness() == (
            ["settings_changed"],
            {"max_sentence_length": 350},
            {"max_sentence_length": 450},
        )
        switch(case, QWEN)
        patch("text", remove_diacritics=True)
        assert freshness() == (
            ["settings_changed"],
            {"remove_diacritics": False},
            {"remove_diacritics": True},
        )
        patch("text", remove_diacritics=False)
        assert freshness()[0] == []

    check()
    # A text prepared before the settings were recorded: its plan has them.
    rewrite(metadata_json={"segment_count": 1})
    check()
    # Settings this user may not run with leave the answer open, not an error.
    resolve = case.settings.__class__.resolve

    def refuse_speech(service, session_id, sections=None, *args, **kwargs):
        if sections == ["tts"]:
            raise HostFieldRefused(("audio_cpp_executable",), where="tts")
        return resolve(service, session_id, sections, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(case.settings.__class__, "resolve", refuse_speech)
        assert freshness()[0] == ["settings_unverifiable"]
    # A plan that was not made with the text's own settings proves nothing.
    rewrite(settings_hash="another run")
    assert freshness()[0] == ["settings_unverifiable"]


def test_an_identical_copy_of_the_prepared_text_keeps_the_plan(case):
    def choose(artifact_id):
        with case.database.immediate_session() as unit:
            choose_artifact(unit, case.record.id, "prepare_text", artifact_id)
        return case.handlers.refresh_generation_plan(case.record.id, {})

    def run():
        payload = case.services.workflows.resolve_stage(case.record.id, "prepare_text").payload
        return case.handlers.prepare_text(payload, lambda *_: None, threading.Event())

    first = case.initial_result["artifact_id"]
    second = run()["artifact_id"]
    assert first != second
    choose(first)
    status = speech_plan_status(case.services, case.record.id, summary=True)
    assert status["items"][0]["compatible"] is True
    # Another block length still cuts the text again before generating.
    case.revision_id = state(case)["active"]
    switch(case, BREEZE)
    queued = prepare(case)
    assert (queued["status"], queued["target_chars"]) == ("queued", 450)
    assert execute(case, queued)["generation_plan_revision_id"] != case.revision_id

    case.source_path.write_text("Another narrator describes the village.", encoding="utf-8")
    run()
    with pytest.raises(RevisionConflict, match="differs from the speech plan"):
        choose(first)


def test_the_first_preparation_has_no_audio_reuse_key(case):
    assert "audio_reuse" not in case.initial_result


def test_qwen_breeze_vox_transitions_refresh_to_real_budget_without_synthesis(case):
    original = case.revision_id
    assert prepare(case)["status"] == "current"
    switch(case, VOX)
    before = state(case)
    assert prepare(case)["status"] == "current"
    assert state(case) == before
    switch(case, QWEN)
    for model, target in ((BREEZE, 450), (VOX, 350)):
        switch(case, model)
        queued = prepare(case)
        assert queued["status"] == "queued"
        assert queued["target_chars"] == target
        with case.database.session() as unit:
            payload = unit.get(m.Job, queued["job_id"]).payload_json
            assert payload["settings"]["_audiobook_tts_settings"]["model"] == model
            assert payload[GUARD_KEY]["revision_id"] == case.revision_id
        # Duplicate requests cannot enqueue a second replacement.
        with pytest.raises(RevisionConflict):
            prepare(case)
        result = execute(case, queued)
        case.revision_id = result["generation_plan_revision_id"]
        assert result["segmentation_budget"]["target_chars"] == target
        with case.database.session() as unit:
            rows = list(
                unit.scalars(
                    select(m.GenerationSegment).where(
                        m.GenerationSegment.plan_revision_id == case.revision_id
                    )
                )
            )
            assert rows and max(len(row.text) for row in rows) <= target
            assert unit.get(m.SpeechPlanReview, case.revision_id) is None
            assert unit.scalar(select(func.count()).select_from(m.GenerationRun)) == 0
            assert unit.get(m.GenerationPlanRevision, original) is not None
        assert prepare(case)["status"] == "current"


def test_manual_74_remains_manual_across_models(case):
    current = case.settings.get(case.record.id, "text")
    case.settings.patch(
        case.record.id,
        "text",
        current["revision"],
        {
            "audiobook_chunking": "manual",
            "max_sentence_length": 74,
        },
    )
    first = execute(case, prepare(case))
    case.revision_id = first["generation_plan_revision_id"]
    assert first["segmentation_budget"]["target_chars"] == 74
    for model in (BREEZE, VOX):
        switch(case, model)
        before = state(case)
        assert prepare(case)["status"] == "current"
        assert state(case) == before


@pytest.mark.parametrize(
    "change",
    [
        "segment",
        "topology",
        "optimized",
        "annotated",
        "performance",
        "missing_provenance",
        "voice_selection",
    ],
)
def test_preserves_authored_or_unknown_plans(case, change):
    switch(case, BREEZE)
    with case.database.immediate_session() as unit:
        revision = unit.get(m.GenerationPlanRevision, case.revision_id)
        row = unit.scalar(
            select(m.GenerationSegment).where(m.GenerationSegment.plan_revision_id == revision.id)
        )
        if change == "segment":
            row.revision += 1
        elif change == "topology":
            revision.operation_json = {"action": "split"}
        elif change == "optimized":
            row.optimized_text = "Authored speech text."
        elif change == "annotated":
            artifact = unit.get(m.Artifact, revision.settings_json["_source_artifact_id"])
            artifact.metadata_json = {"segmentation": {"policy_applied": False}}
        elif change == "performance":
            unit.add(
                m.PerformancePlan(
                    session_id=case.record.id,
                    plan_revision_id=revision.id,
                    base_signature=plan_signature(unit, revision.id),
                )
            )
        elif change == "voice_selection":
            row.voice = "Authored voice"
        else:
            revision.settings_json = {
                key: value
                for key, value in revision.settings_json.items()
                if key != "_source_artifact_id"
            }
    before = state(case)
    result = prepare(case)
    if change == "segment":
        # Only the block's revision counter rose (a mark); that is run state,
        # not a content edit, so the plan is still refreshed.
        assert result["status"] == "queued"
    else:
        assert result["status"] == "preserved"
        assert result["message"]
        assert state(case) == before


def test_a_reviewed_plan_is_never_prepared_again_by_itself(case):
    with case.database.immediate_session() as unit:
        unit.add(
            m.SpeechPlanReview(
                revision_id=case.revision_id, content_hash=plan_signature(unit, case.revision_id)
            )
        )
    switch(case, BREEZE)
    before = state(case)
    response = prepare(case)
    assert response["status"] == "preserved"
    assert "reviewed" in response["message"]
    assert response["changed_settings"]
    assert state(case) == before


def test_explicit_historical_settings_and_other_workflow_are_read_only(case):
    switch(case, BREEZE)
    with case.database.immediate_session() as unit:
        run = m.GenerationRun(
            session_id=case.record.id,
            plan_revision_id=case.revision_id,
            settings_hash="old",
            settings_snapshot_json={},
            status="completed",
        )
        unit.add(run)
        unit.flush()
        run_id = run.id
    before = state(case)
    assert prepare(case, settings_source_run_id=run_id)["status"] == "current"
    assert state(case) == before
    with pytest.raises(ValueError, match="unavailable"):
        prepare(case, settings_source_run_id="another-session-run")
    with case.database.immediate_session() as unit:
        unit.get(m.SessionRecord, case.record.id).workflow_kind = "voiceover"
    before = state(case)
    assert prepare(case)["status"] == "current"
    assert state(case) == before


@pytest.mark.parametrize("when", ["before_start", "before_publish"])
@pytest.mark.parametrize(
    "change",
    ["plan", "segment", "text", "settings", "global_settings", "performance", "selection", "file"],
)
def test_concurrent_drift_never_publishes(case, monkeypatch, when, change):
    switch(case, BREEZE)
    queued = prepare(case)
    with case.database.session() as unit:
        payload = json.loads(json.dumps(unit.get(m.Job, queued["job_id"]).payload_json))
    before = state(case)

    def drift():
        if change == "file":
            case.source_path.write_text("Externally changed source text.")
            return
        with case.database.immediate_session() as unit:
            revision = unit.get(m.GenerationPlanRevision, case.revision_id)
            if change == "plan":
                unit.get(m.GenerationPlan, revision.plan_id).active_revision_id = None
            elif change == "segment":
                row = unit.scalar(
                    select(m.GenerationSegment).where(
                        m.GenerationSegment.plan_revision_id == revision.id
                    )
                )
                row.text = "Concurrent authored text."
                row.revision += 1
            elif change == "text":
                case.source.metadata_json = {"edited": True}
                unit.get(m.Artifact, case.source.id).content_hash = "new text hash"
            elif change == "performance":
                unit.add(
                    m.PerformancePlan(
                        session_id=case.record.id,
                        plan_revision_id=revision.id,
                        base_signature="concurrent",
                    )
                )
            elif change == "global_settings":
                workspace = initial_personal_workspace(unit)
                unit.add(
                    m.WorkspaceSetting(
                        workspace_id=workspace.id,
                        key="defaults.text",
                        value_json={"remove_quotation_marks": True},
                    )
                )
            elif change == "selection":
                selection = unit.get(m.SessionStageSelection, (case.record.id, "clean_source"))
                selection.revision += 1
            else:
                row = unit.get(m.SessionSetting, (case.record.id, "tts"))
                row.revision += 1
                row.value_json = {**row.value_json, "model": VOX}

    if when == "before_start":
        drift()
    else:
        # Progress occurs after preprocessing but before the final writer.
        def progress(value, _detail=None):
            if value == 0.9:
                drift()

    with pytest.raises(RevisionConflict):
        case.handlers.prepare_text(
            payload, progress if when == "before_publish" else lambda *_: None, threading.Event()
        )
    after = state(case)
    assert after["revisions"] == before["revisions"]
    assert after["artifacts"] == before["artifacts"]


def test_different_latest_clean_text_is_preserved(case):
    other = case.source_path.with_name("other.txt")
    other.write_text("A different document.")
    ArtifactService(case.database, case.handlers.paths).register(
        other, kind="text", role="clean_text", session_id=case.record.id
    )
    switch(case, BREEZE)
    before = state(case)
    assert prepare(case)["status"] == "preserved"
    assert state(case) == before


def test_explicit_prepared_text_selection_advances_atomically(case):
    with case.database.immediate_session() as unit:
        revision = unit.get(m.GenerationPlanRevision, case.revision_id)
        old_artifact_id = revision.settings_json["_source_artifact_id"]
        selection = unit.get(m.SessionStageSelection, (case.record.id, "prepare_text"))
        selection.artifact_id = old_artifact_id
        previous_revision = selection.revision
    assert selected_text(case.services, case.record.id)["artifact_id"] == old_artifact_id
    switch(case, BREEZE)
    result = execute(case, prepare(case))
    assert selected_text(case.services, case.record.id)["artifact_id"] == result["artifact_id"]
    with case.database.session() as unit:
        selection = unit.get(m.SessionStageSelection, (case.record.id, "prepare_text"))
        assert selection.artifact_id == result["artifact_id"]
        assert selection.revision == previous_revision + 1
        assert (
            unit.get(m.SessionStageSelection, (case.record.id, "clean_source")).artifact_id
            == case.source.id
        )


def test_segmentation_preview_overrides_use_production_budgets_without_writes(case):
    before = state(case)
    for model, target in ((QWEN, 350), (BREEZE, 450), (VOX, 350)):
        result = preview_audiobook_segmentation(
            case.services, case.record.id, tts={"service": "audio_cpp", "model": model}
        )
        assert result["segmentation"]["target_chars"] == target
        assert result["model_default_segmentation"]["target_chars"] == target
    result = preview_audiobook_segmentation(
        case.services,
        case.record.id,
        tts={"service": "audio_cpp", "model": VOX},
        text={"audiobook_chunking": "manual", "max_sentence_length": 74},
    )
    assert result["segmentation"]["target_chars"] == 74
    assert result["model_default_segmentation"]["target_chars"] == 350
    assert state(case) == before


def test_invalid_execution_actor_cannot_enqueue(case):
    switch(case, BREEZE)
    before = state(case)
    with execution_actor_scope(object()), pytest.raises(AccessDenied):
        prepare(case)
    assert state(case) == before


def test_current_plan_does_not_require_edit_but_refresh_does(case):
    auth = AuthService(case.database)
    owner = auth.initial_account()
    scopes = frozenset({"app.read", "app.run"})
    browser = auth.browser_sessions.issue(
        owner.user_id,
        owner.auth_revision,
        subject="read-run",
        principal_kind="owner_session",
        scopes=scopes,
    )
    actor = UserActor(
        owner.user_id,
        owner.auth_revision,
        "read-run",
        "owner_session",
        scopes,
        browser_session_id=browser.record_id,
    )
    with execution_actor_scope(actor):
        assert prepare(case)["status"] == "current"
    switch(case, BREEZE)
    before = state(case)
    with execution_actor_scope(actor), pytest.raises(AccessDenied):
        prepare(case)
    assert state(case) == before


def test_plan_bound_sound_placements_are_preserved(case):
    switch(case, BREEZE)
    with case.database.immediate_session() as unit:
        workspace = initial_personal_workspace(unit)
        variant = m.SoundVariant(workspace_id=workspace.id)
        sound = ProjectSoundPlan(
            session_id=case.record.id, revision=1, speech_plan_revision_id=case.revision_id
        )
        unit.add_all([variant, sound])
        unit.flush()
        unit.add(
            ProjectSoundCue(
                logical_id=m.new_id(),
                plan_id=sound.id,
                variant_id=variant.id,
                anchor_json={},
                playback_json={},
            )
        )
    before = state(case)
    assert prepare(case)["status"] == "preserved"
    assert state(case) == before


def test_a_mark_alone_does_not_count_as_a_review_of_the_plan(case):
    from pandrator.web.generation.generation_service import GenerationService
    from pandrator.web.plans.speech_plan_state import plan_has_edits

    generation = GenerationService(case.database, case.jobs, case.services.workspace_settings)
    with case.database.session() as unit:
        segment = unit.scalar(
            select(m.GenerationSegment)
            .where(m.GenerationSegment.plan_revision_id == case.revision_id)
            .order_by(m.GenerationSegment.ordinal)
        )
        assert not plan_has_edits(unit, case.revision_id)
        segment_id, revision = segment.id, segment.revision
    generation.update_segment(segment_id, revision, {"marked": True})
    with case.database.session() as unit:
        marked_revision = unit.scalar(
            select(m.GenerationSegment.revision).where(m.GenerationSegment.id == segment_id)
        )
        assert marked_revision > revision
        assert not plan_has_edits(unit, case.revision_id)
    generation.update_segment(segment_id, marked_revision, {"text": "Changed display text."})
    with case.database.session() as unit:
        assert plan_has_edits(unit, case.revision_id)
