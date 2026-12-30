"""Persistence, worker-fencing, and publication tests for sound mixes."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import threading
import wave
from datetime import timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from sqlalchemy import event, select

from pandrator.logic.media.media_process import MediaProcessCancelled, MediaProcessResult
from pandrator.runtime import DataPaths
from pandrator.web.artifacts.artifacts import ArtifactService, sha256_file
from pandrator.web.db.database import Database, upgrade_database
from pandrator.web.db.job_execution import current_job_lease
from pandrator.web.db.models import (
    Artifact,
    ArtifactEdge,
    AudioTake,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationSegment,
    Job,
    OutputAssembly,
    SessionRecord,
    SoundVariant,
    utcnow,
)
from pandrator.web.jobs import jobs as jobs_module
from pandrator.web.jobs.jobs import JobQueue
from pandrator.web.jobs.workflow_output_context import OutputWorkflowContext
from pandrator.web.ownership.job_identity import job_creation_ownership
from pandrator.web.projects.identity import create_session_project
from pandrator.web.sounds import sound_mix_manifest
from pandrator.web.sounds.sound_mix_service import SoundMixService
from pandrator.web.sounds.sound_mix_state import invalidate_sound_mixes
from pandrator.web.sounds.sound_project_models import ProjectSoundCue
from pandrator.web.sounds.sound_workflow_outputs import finish_sound_assembly


def _write_pcm(path: Path, frames: int, value: int = 100) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = np.full(frames, value, dtype="<i2")
    with wave.open(str(path), "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(8000)
        writer.writeframes(data.tobytes())


def _frames(path: Path) -> int:
    with wave.open(str(path), "rb") as reader:
        return reader.getnframes()


def _read_values(path: Path) -> list[int]:
    with wave.open(str(path), "rb") as reader:
        return np.frombuffer(reader.readframes(reader.getnframes()), dtype="<i2").tolist()


class SoundMixDomain:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.paths = DataPaths.from_value(root / "data").ensure()
        self.database = Database(self.paths.database)
        upgrade_database(self.database.path)
        monkeypatch.setattr(jobs_module, "ensure_app_job_allowed", lambda _path: None)
        self.artifacts = ArtifactService(self.database, self.paths)
        self.jobs = JobQueue(self.database)
        self.service = SoundMixService(
            self.database,
            self.paths,
            self.artifacts,
            self.jobs,
        )
        effect_path = self.paths.artifacts / "effect.wav"
        _write_pcm(effect_path, 8000, 500)
        effect = self.artifacts.register(effect_path, kind="audio", role="sound.original")
        with self.database.immediate_session() as session:
            variant = SoundVariant(
                workspace_id=effect.workspace_id,
                artifact_id=effect.id,
                state="ready",
                sample_rate=8000,
                channels=1,
                frame_count=8000,
                duration_seconds=1.0,
            )
            session.add(variant)
            session.flush()
            self.variant_id = variant.id
            self.effect_artifact_id = effect.id
        self.audiobook = self.create_session("audiobook", 16000, with_takes=True)
        self.voiceover = self.create_session("voiceover", 12000, with_takes=False)
        self.no_cues = self.create_session("audiobook", 16000, with_takes=True)

    def create_session(
        self, workflow_kind: str, frame_count: int, *, with_takes: bool
    ) -> dict[str, Any]:
        with self.database.immediate_session() as session:
            record = SessionRecord(name=f"{workflow_kind} project", workflow_kind=workflow_kind)
            create_session_project(session, record)
            session_id = record.id
            storage_key = record.storage_key
            segment_ids: list[str] = []
            if with_takes:
                plan = GenerationPlan(session_id=session_id)
                session.add(plan)
                session.flush()
                revision = GenerationPlanRevision(
                    plan_id=plan.id,
                    revision_number=1,
                    content_hash=f"speech-{session_id}",
                )
                session.add(revision)
                session.flush()
                plan.active_revision_id = revision.id
                for ordinal, text in enumerate(("Requested first text", "Requested second text")):
                    segment = GenerationSegment(
                        plan_revision_id=revision.id,
                        ordinal=ordinal,
                        text=text,
                    )
                    session.add(segment)
                    session.flush()
                    segment_ids.append(segment.id)

        take_ids: list[str] = []
        take_artifact_ids: list[str] = []
        if with_takes:
            for index, segment_id in enumerate(segment_ids):
                take_path = self.paths.artifacts / f"take-{session_id}-{index}.wav"
                _write_pcm(take_path, 8000, 1000 + index)
                take_artifact = self.artifacts.register(
                    take_path,
                    kind="audio",
                    role="tts_audio",
                    session_id=session_id,
                    metadata={"synthesized_text": f"Actual spoken wording {index}"},
                )
                with self.database.immediate_session() as session:
                    take = AudioTake(
                        generation_segment_id=segment_id,
                        artifact_id=take_artifact.id,
                        status="completed",
                        is_active=True,
                        duration_ms=1000,
                    )
                    session.add(take)
                    session.flush()
                    take_ids.append(take.id)
                    take_artifact_ids.append(take_artifact.id)

        base_path = self.paths.sessions / storage_key / "base.wav"
        _write_pcm(base_path, frame_count, 100)
        metadata: dict[str, Any] = {
            "audio_timeline": {
                "version": 1,
                "sample_rate_hz": 8000,
                "total_frames": frame_count,
            },
            "chapters": [
                {"title": "First", "start_ms": 0},
                {"title": "Second", "start_ms": 1000},
            ],
        }
        if with_takes:
            metadata["takes"] = [
                {
                    "take_id": take_ids[0],
                    "segment_id": segment_ids[0],
                    "artifact_id": take_artifact_ids[0],
                    "start_frame": 0,
                    "end_frame": 8000,
                },
                {
                    "take_id": take_ids[1],
                    "segment_id": segment_ids[1],
                    "artifact_id": take_artifact_ids[1],
                    "start_frame": 8000,
                    "end_frame": 16000,
                },
            ]
        base = self.artifacts.register(
            base_path,
            kind="audio",
            role="assembled_audio",
            session_id=session_id,
            metadata=metadata,
        )
        return {
            "session_id": session_id,
            "base": base,
            "base_path": base_path,
            "segment_ids": segment_ids,
            "take_ids": take_ids,
            "take_artifact_ids": take_artifact_ids,
        }

    def add_cue(
        self,
        project: dict[str, Any],
        anchor: dict[str, Any],
        playback: dict[str, Any],
        revision: int = 0,
    ) -> str:
        with self.database.immediate_session() as session:
            result = self.service.project_sounds.add_in_session(
                session,
                project["session_id"],
                {
                    "expected_revision": revision,
                    "variant_id": self.variant_id,
                    "anchor": anchor,
                    "playback": playback,
                },
            )
            return str(result["cue"]["logical_id"])

    def dispose(self) -> None:
        self.database.dispose()


@pytest.fixture
def domain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    value = SoundMixDomain(tmp_path, monkeypatch)
    try:
        yield value
    finally:
        value.dispose()


def _render(domain: SoundMixDomain, project: dict[str, Any], **kwargs: Any) -> Artifact:
    return domain.service.render_for_artifact(
        project["session_id"],
        project["base"].id,
        progress=kwargs.pop("progress", lambda _fraction, _detail: None),
        cancel_event=kwargs.pop("cancel_event", threading.Event()),
        **kwargs,
    )


def test_no_effects_returns_original_artifact_identity(domain: SoundMixDomain) -> None:
    project = domain.no_cues
    prepared = domain.service.prepare(project["session_id"], project["base"].id)
    assert prepared.has_cues is False
    result = _render(domain, project)
    assert result.id == project["base"].id
    assert domain.service.get_status(project["session_id"])["status"] == "inactive"


def test_already_mixed_audio_cannot_be_used_as_base_or_timeline(
    domain: SoundMixDomain,
) -> None:
    project = domain.no_cues
    mixed_paths = []
    for label in ("base", "timeline"):
        path = domain.paths.sessions / project["base"].id / f"{label}-mix.wav"
        _write_pcm(path, 16000)
        mixed_paths.append(
            domain.artifacts.register(
                path,
                kind="audio",
                role="sound_mix.audio",
                session_id=project["session_id"],
            )
        )
    with pytest.raises(ValueError, match="already a sound mix"):
        domain.service.prepare(project["session_id"], mixed_paths[0].id)
    with pytest.raises(ValueError, match="already a sound mix"):
        domain.service.prepare(
            project["session_id"],
            project["base"].id,
            timeline_artifact_id=mixed_paths[1].id,
        )


def test_fixed_timeline_probe_uses_exact_duration_ticks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "quarter-second.wav"
    _write_pcm(path, 2001)
    payload = {
        "streams": [
            {
                "sample_rate": "8000",
                "channels": 1,
                "duration_ts": "2001",
                "time_base": "1/8000",
                "duration": "N/A",
            }
        ]
    }
    monkeypatch.setattr(
        sound_mix_manifest,
        "run_media_process",
        lambda *_args, **_kwargs: MediaProcessResult(0, stdout=json.dumps(payload)),
    )
    assert sound_mix_manifest._base_geometry({"metadata_json": {}}, "voiceover", path) == (
        8000,
        1,
        2001,
        True,
    )


def test_admission_reuses_job_and_status_uses_at_most_three_selects(
    domain: SoundMixDomain, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = domain.audiobook
    domain.add_cue(
        project,
        {"kind": "before_segment", "segment_id": project["segment_ids"][1]},
        {"mode": "insert", "fade_in_ms": 0, "fade_out_ms": 0},
    )
    prepared = domain.service.prepare(project["session_id"], project["base"].id)
    assert prepared.payload.keys() == {
        "session_id",
        "base_artifact_id",
        "base_content_hash",
        "timeline_artifact_id",
        "timeline_content_hash",
        "sound_plan_id",
        "sound_plan_revision",
        "speech_plan_revision_id",
        "request_fingerprint",
    }
    assert str(domain.paths.root) not in repr(prepared.payload)
    with domain.database.immediate_session() as session:
        first = domain.service.admit_in_session(session, prepared)
    with domain.database.immediate_session() as session:
        second = domain.service.admit_in_session(session, prepared)
    assert first["status"] == "queued"
    assert first["job_id"] == second["job_id"]
    with domain.database.snapshot_session() as session:
        job = session.get(Job, first["job_id"])
        assert job is not None
        assert job.kind == "sound.mix"
        assert job.session_id == project["session_id"]
        assert job.max_attempts == 1
        assert job.resource_keys_json == [f"session:{project['session_id']}"]
        assert str(domain.paths.root) not in repr(job.payload_json)

    statements: list[str] = []

    def count_select(_connection, _cursor, statement, _parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    monkeypatch.setattr(
        "pandrator.web.sounds.sound_mix_admission.sha256_file",
        lambda _path: pytest.fail("status must not hash artifacts"),
    )
    monkeypatch.setattr(
        "pandrator.web.sounds.sound_mix_manifest.preferred_pcm_format",
        lambda *_args, **_kwargs: pytest.fail("status must not probe audio"),
    )
    monkeypatch.setattr(
        "pandrator.web.sounds.sound_mix_manifest.run_media_process",
        lambda *_args, **_kwargs: pytest.fail("status must not decode audio"),
    )
    event.listen(domain.database.engine, "before_cursor_execute", count_select)
    try:
        status = domain.service.get_status(project["session_id"], project["base"].id)
    finally:
        event.remove(domain.database.engine, "before_cursor_execute", count_select)
    assert len(statements) <= 3
    assert status["status"] == "queued"
    assert status["job_id"] == first["job_id"]


def test_status_says_why_the_sounds_are_not_in_the_recording(domain: SoundMixDomain) -> None:
    project = domain.create_session("audiobook", 16000, with_takes=True)
    domain.add_cue(
        project,
        {"kind": "before_segment", "segment_id": project["segment_ids"][1]},
        {"mode": "insert", "fade_in_ms": 0, "fade_out_ms": 0},
    )
    session_id, base_id = project["session_id"], project["base"].id

    def finished(**values: Any) -> None:
        with domain.database.immediate_session() as session:
            owner = job_creation_ownership(session, session_id=session_id)
            session.add(
                Job(
                    session_id=session_id,
                    workspace_id=owner.workspace_id,
                    project_id=owner.project_id,
                    finished_at=utcnow(),
                    **values,
                )
            )

    assert domain.service.get_status(session_id, base_id)["error"] is None
    # The assembly kept its speech and left the sounds out, with the reason in its result.
    finished(
        kind="generation.assemble",
        status="succeeded",
        result_json={"artifact_id": base_id, "sound_mix_error": "The bell has no place."},
    )
    status = domain.service.get_status(session_id, base_id)
    assert (status["status"], status["error"]) == ("idle", "The bell has no place.")
    assert domain.service.get_status(session_id)["error"] is None

    prepared = domain.service.prepare(session_id, base_id)
    finished(
        kind="sound.mix",
        status="failed",
        payload_json=dict(prepared.payload),
        error_message="The bell cannot be read.",
    )
    status = domain.service.get_status(session_id, base_id)
    assert (status["status"], status["error"]) == ("failed", "The bell cannot be read.")

    # Another set of sounds: the reason belonged to the one before.
    domain.add_cue(
        project,
        {"kind": "after_segment", "segment_id": project["segment_ids"][1]},
        {"mode": "insert", "fade_in_ms": 0, "fade_out_ms": 0},
        revision=1,
    )
    assert domain.service.get_status(session_id, base_id)["error"] is None


def test_insert_between_frozen_takes_remaps_chapters_and_exact_cache(
    domain: SoundMixDomain,
) -> None:
    project = domain.audiobook
    domain.add_cue(
        project,
        {"kind": "before_segment", "segment_id": project["segment_ids"][1]},
        {"mode": "insert", "fade_in_ms": 0, "fade_out_ms": 0},
    )
    base_hash = sha256_file(project["base_path"])
    effect = domain.artifacts.resolve(domain.effect_artifact_id)[1]
    effect_hash = sha256_file(effect)
    mixed = _render(domain, project)
    mixed_path = domain.paths.managed_path(mixed.relative_path)
    assert _frames(mixed_path) == 24000
    metadata = mixed.metadata_json
    assert metadata["audio_timeline"]["total_frames"] == 24000
    assert [(row["start_frame"], row["end_frame"]) for row in metadata["takes"]] == [
        (0, 8000),
        (16000, 24000),
    ]
    assert metadata["chapters"][1]["start_ms"] == 2000
    assert metadata["sound_mix"]["insertions"] == [{"base_frame": 8000, "added_frames": 8000}]
    assert metadata["sound_mix"]["frame_plan"]["total_frames"] == 24000
    assert "source_path" not in repr(metadata["sound_mix"]["frame_plan"])
    assert sha256_file(project["base_path"]) == base_hash
    assert sha256_file(effect) == effect_hash
    with domain.database.snapshot_session() as session:
        parents = set(
            session.scalars(
                select(ArtifactEdge.parent_artifact_id).where(
                    ArtifactEdge.child_artifact_id == mixed.id
                )
            )
        )
    assert parents == {project["base"].id, domain.effect_artifact_id}
    cached = _render(domain, project)
    assert cached.id == mixed.id
    assert (
        cached.metadata_json["sound_mix"]["request_fingerprint"]
        == metadata["sound_mix"]["request_fingerprint"]
    )

    with domain.database.immediate_session() as session:
        domain.service.project_sounds.update_in_session(
            session,
            project["session_id"],
            session.scalar(
                select(ProjectSoundCue.logical_id).where(
                    ProjectSoundCue.plan_id == metadata["sound_mix"]["sound_plan_id"]
                )
            ),
            {
                "expected_revision": 1,
                "playback": {
                    "mode": "insert",
                    "gain_db": -6.0,
                    "fade_in_ms": 0,
                    "fade_out_ms": 0,
                },
            },
        )
    changed = domain.service.prepare(project["session_id"], project["base"].id)
    assert changed.request_fingerprint != metadata["sound_mix"]["request_fingerprint"]


def test_timed_overlay_applies_trim_gain_fades_without_extending_base(
    domain: SoundMixDomain,
) -> None:
    project = domain.voiceover
    domain.add_cue(
        project,
        {"kind": "source_time", "time_seconds": 0.25},
        {
            "mode": "overlay",
            "offset_ms": 0,
            "gain_db": -6.0,
            "trim_start_seconds": 0.125,
            "trim_end_seconds": 0.75,
            "fade_in_ms": 100,
            "fade_out_ms": 100,
        },
    )
    base_hash = sha256_file(project["base_path"])
    effect = domain.artifacts.resolve(domain.effect_artifact_id)[1]
    effect_hash = sha256_file(effect)
    mixed = _render(domain, project)
    metadata = mixed.metadata_json["sound_mix"]
    assert _frames(domain.paths.managed_path(mixed.relative_path)) == 12000
    clip = metadata["frame_plan"]["clips"][0]
    assert (clip["start_frame"], clip["end_frame"]) == (2000, 7000)
    assert (clip["trim_start_frame"], clip["trim_end_frame"]) == (1000, 6000)
    assert (clip["fade_in_frames"], clip["fade_out_frames"]) == (800, 800)
    assert clip["gain_db"] == -6.0
    assert sha256_file(project["base_path"]) == base_hash
    assert sha256_file(effect) == effect_hash


@pytest.mark.parametrize(
    ("anchor_time", "offset_ms", "fade_ms", "message"),
    [
        (0.1, -200, 0, r'^The sound "Sound" at 0.1 s would start before the recording'),
        (1.5, 0, 0, r'^The sound "Sound" at 1.5 s would start where the recording ends'),
        (0.25, 0, 700, r'^The sound "Sound" at 0.25 s is shorter than its fade'),
    ],
)
def test_a_sound_that_cannot_be_mixed_is_named_with_its_place(
    domain: SoundMixDomain,
    anchor_time: float,
    offset_ms: int,
    fade_ms: int,
    message: str,
) -> None:
    project = domain.create_session("voiceover", 12000, with_takes=False)
    domain.add_cue(
        project,
        {"kind": "source_time", "time_seconds": anchor_time},
        {
            "mode": "overlay",
            "offset_ms": offset_ms,
            "trim_start_seconds": 0.125,
            "trim_end_seconds": 0.75,
            "fade_in_ms": fade_ms,
            "fade_out_ms": 0,
        },
    )
    with pytest.raises(ValueError, match=message):
        _render(domain, project)


def test_after_word_resolution_uses_frozen_take_and_exact_synthesized_text_hash(
    domain: SoundMixDomain,
) -> None:
    project = domain.audiobook
    cue_id = domain.add_cue(
        project,
        {
            "kind": "after_word",
            "segment_id": project["segment_ids"][0],
            "quote": "word",
            "occurrence": 1,
        },
        {"mode": "insert", "fade_in_ms": 0, "fade_out_ms": 0},
    )
    take_id = project["take_ids"][0]
    take_hash = domain.artifacts.resolve(project["take_artifact_ids"][0])[0].content_hash
    spoken = "Actual spoken wording 0"
    transcript_hash = hashlib.sha256(spoken.encode("utf-8")).hexdigest()
    with domain.database.immediate_session() as session:
        cue = session.scalar(select(ProjectSoundCue).where(ProjectSoundCue.logical_id == cue_id))
        assert cue is not None
        cue.anchor_json = {
            "kind": "after_word",
            "segment_id": project["segment_ids"][0],
            "quote": "word",
            "occurrence": 1,
            "resolution": {
                "status": "ready",
                "take_id": take_id,
                "artifact_id": project["take_artifact_ids"][0],
                "take_content_hash": take_hash,
                "transcript_hash": transcript_hash,
                "take_frame": 4000,
                "take_sample_rate": 8000,
            },
        }
        cue.placement_status = "ready"
    prepared = domain.service.prepare(project["session_id"], project["base"].id)
    assert prepared.cues[0]["anchor_frame"] == 4000

    with domain.database.immediate_session() as session:
        cue = session.scalar(select(ProjectSoundCue).where(ProjectSoundCue.logical_id == cue_id))
        assert cue is not None
        anchor = dict(cue.anchor_json)
        anchor["resolution"] = {**anchor["resolution"], "artifact_id": "different-artifact"}
        cue.anchor_json = anchor
    with pytest.raises(ValueError, match="needs a place"):
        domain.service.prepare(project["session_id"], project["base"].id)

    with domain.database.immediate_session() as session:
        cue = session.scalar(select(ProjectSoundCue).where(ProjectSoundCue.logical_id == cue_id))
        assert cue is not None
        anchor = dict(cue.anchor_json)
        anchor["resolution"] = {
            **anchor["resolution"],
            "artifact_id": project["take_artifact_ids"][0],
            "transcript_hash": hashlib.sha256(b"Requested first text").hexdigest(),
        }
        cue.anchor_json = anchor
    with pytest.raises(ValueError, match="needs a place"):
        domain.service.prepare(project["session_id"], project["base"].id)

    with domain.database.immediate_session() as session:
        cue = session.scalar(select(ProjectSoundCue).where(ProjectSoundCue.logical_id == cue_id))
        assert cue is not None
        anchor = dict(cue.anchor_json)
        anchor["resolution"] = {
            **anchor["resolution"],
            "take_id": "not-in-frozen-manifest",
            "transcript_hash": transcript_hash,
        }
        cue.anchor_json = anchor
    with pytest.raises(ValueError, match="needs a place"):
        domain.service.prepare(project["session_id"], project["base"].id)


def test_a_message_quotes_only_passages_of_its_own_project(domain: SoundMixDomain) -> None:
    project, other = domain.audiobook, domain.no_cues
    cue_id = domain.add_cue(
        project,
        {"kind": "after_segment", "segment_id": project["segment_ids"][0]},
        {"mode": "overlay", "fade_in_ms": 0, "fade_out_ms": 0},
    )
    for segment_id, quoted in ((project["segment_ids"][0], True), (other["segment_ids"][0], False)):
        with domain.database.immediate_session() as session:
            cue = session.scalar(
                select(ProjectSoundCue).where(ProjectSoundCue.logical_id == cue_id)
            )
            assert cue is not None
            cue.anchor_json = {**cue.anchor_json, "segment_id": segment_id}
            cue.placement_status = "needs_placement"
        with pytest.raises(ValueError, match="needs a place") as refusal:
            domain.service.prepare(project["session_id"], project["base"].id)
        assert ("Requested first text" in str(refusal.value)) is quoted


def test_a_sound_longer_than_the_recording_is_cut_and_reported(domain: SoundMixDomain) -> None:
    project = domain.create_session("voiceover", 12000, with_takes=False)
    cue_id = domain.add_cue(
        project,
        {"kind": "source_time", "time_seconds": 1.3},
        {
            "mode": "overlay",
            "trim_start_seconds": 0.125,
            "trim_end_seconds": 0.75,
            "fade_in_ms": 0,
            "fade_out_ms": 0,
        },
    )
    artifact = _render(domain, project)
    mix = artifact.metadata_json["sound_mix"]
    (clip,) = mix["clips"]
    assert (clip["start_frame"], clip["end_frame"]) == (10400, 12000)
    assert mix["shortened_cues"] == [{"cue_id": cue_id, "cut_frames": 3400}]
    assert mix["limited_samples"] == 0


def test_a_word_placed_sound_of_a_voiceover_says_what_to_do(domain: SoundMixDomain) -> None:
    project = domain.create_session("voiceover", 16000, with_takes=True)
    word = {
        "kind": "after_word",
        "segment_id": project["segment_ids"][0],
        "quote": "word",
        "occurrence": 1,
    }
    playback = {"mode": "overlay", "fade_in_ms": 0, "fade_out_ms": 0}
    with pytest.raises(ValueError, match="after a word in audiobooks only"):
        domain.add_cue(project, word, playback)
    # Earlier versions accepted it, measured the place and called it ready.
    cue_id = domain.add_cue(
        project, {"kind": "after_segment", "segment_id": project["segment_ids"][0]}, playback
    )
    with domain.database.immediate_session() as session:
        saved = session.scalar(select(ProjectSoundCue).where(ProjectSoundCue.logical_id == cue_id))
        assert saved is not None
        saved.anchor_json = word
    take_hash = domain.artifacts.resolve(project["take_artifact_ids"][0])[0].content_hash
    with domain.database.immediate_session() as session:
        cue = session.scalar(select(ProjectSoundCue).where(ProjectSoundCue.logical_id == cue_id))
        assert cue is not None
        cue.anchor_json = {
            **cue.anchor_json,
            "resolution": {
                "status": "ready",
                "take_id": project["take_ids"][0],
                "artifact_id": project["take_artifact_ids"][0],
                "take_content_hash": take_hash,
                "transcript_hash": hashlib.sha256(b"Actual spoken wording 0").hexdigest(),
                "take_frame": 4000,
                "take_sample_rate": 8000,
            },
        }
        cue.placement_status = "ready"
    with pytest.raises(
        ValueError, match='The sound "Sound" after "word" in passage 1.*cannot be used'
    ):
        domain.service.prepare(project["session_id"], project["base"].id)

    def change(revision: int, **changes: Any) -> dict[str, Any]:
        with domain.database.immediate_session() as session:
            return domain.service.project_sounds.update_in_session(
                session,
                project["session_id"],
                cue_id,
                {"expected_revision": revision, "anchor": word, "playback": playback, **changes},
            )

    with pytest.raises(ValueError, match="after a word in audiobooks only"):
        change(1, included=True)
    assert change(1, included=False)["revision"] == 2
    domain.service.prepare(project["session_id"], project["base"].id)


def test_worker_payload_is_path_free_and_changed_fingerprint_is_rejected(
    domain: SoundMixDomain,
    monkeypatch,
) -> None:
    project = domain.audiobook
    domain.add_cue(
        project,
        {"kind": "before_segment", "segment_id": project["segment_ids"][1]},
        {"mode": "insert", "fade_in_ms": 0, "fade_out_ms": 0},
    )
    prepared = domain.service.prepare(project["session_id"], project["base"].id)
    with domain.database.immediate_session() as session:
        receipt = domain.service.admit_in_session(session, prepared)
        job = session.get(Job, receipt["job_id"])
        assert job is not None
        job.status = "running"
        job.lease_owner = "worker"
        job.lease_generation = 4
        job.lease_expires_at = utcnow() + timedelta(minutes=2)
    payload = {
        **prepared.payload,
        "_job_id": receipt["job_id"],
        "_lease_generation": 4,
        "request_fingerprint": "changed-fingerprint",
    }
    lease = current_job_lease.set(
        {"job_id": receipt["job_id"], "owner_id": "worker", "lease_generation": 4}
    )

    def no_preparation(*_args, **_kwargs):
        pytest.fail("A mismatched accepted job reached media preparation")

    monkeypatch.setattr(domain.service, "prepare", no_preparation)
    try:
        with pytest.raises(ValueError, match="no longer matches its accepted request"):
            domain.service.run_mix(payload, lambda _fraction, _detail: None, threading.Event())
    finally:
        current_job_lease.reset(lease)
    assert str(domain.paths.root) not in repr(prepared.payload)
    assert "base_path" not in prepared.payload


def test_worker_renders_with_current_lease_and_returns_path_free_receipt(
    domain: SoundMixDomain,
) -> None:
    project = domain.audiobook
    domain.add_cue(
        project,
        {"kind": "before_segment", "segment_id": project["segment_ids"][1]},
        {"mode": "insert", "fade_in_ms": 0, "fade_out_ms": 0},
    )
    prepared = domain.service.prepare(project["session_id"], project["base"].id)
    with domain.database.immediate_session() as session:
        admitted = domain.service.admit_in_session(session, prepared)
        job = session.get(Job, admitted["job_id"])
        assert job is not None
        job.status = "running"
        job.lease_owner = "worker"
        job.lease_generation = 5
        job.lease_expires_at = utcnow() + timedelta(minutes=2)
    payload = {
        **prepared.payload,
        "_job_id": admitted["job_id"],
        "_lease_generation": 5,
    }
    lease = current_job_lease.set(
        {"job_id": admitted["job_id"], "owner_id": "worker", "lease_generation": 5}
    )
    try:
        receipt = domain.service.run_mix(
            payload,
            lambda _fraction, _detail: None,
            threading.Event(),
        )
    finally:
        current_job_lease.reset(lease)
    assert receipt["status"] == "ready"
    assert receipt["cache_hit"] is False
    assert receipt["artifact_id"]
    assert receipt["mix_signature"]
    assert str(domain.paths.root) not in repr(receipt)


def test_a_mix_another_worker_took_and_a_cancelled_one_do_not_publish(
    domain: SoundMixDomain,
) -> None:
    project = domain.audiobook
    domain.add_cue(
        project,
        {"kind": "before_segment", "segment_id": project["segment_ids"][1]},
        {"mode": "insert", "fade_in_ms": 0, "fade_out_ms": 0},
    )
    prepared = domain.service.prepare(project["session_id"], project["base"].id)
    with domain.database.immediate_session() as session:
        admitted = domain.service.admit_in_session(session, prepared)
        job = session.get(Job, admitted["job_id"])
        assert job is not None
        job.status = "running"
        job.lease_owner = "worker"
        job.lease_generation = 7
        job.lease_expires_at = utcnow() + timedelta(minutes=2)
    payload = {
        **prepared.payload,
        "_job_id": admitted["job_id"],
        "_lease_generation": 6,
    }
    lease = current_job_lease.set(
        {"job_id": admitted["job_id"], "owner_id": "worker", "lease_generation": 6}
    )
    try:
        with pytest.raises(ValueError, match="publication lease"):
            domain.service.run_mix(payload, lambda _fraction, _detail: None, threading.Event())
    finally:
        current_job_lease.reset(lease)
    with domain.database.snapshot_session() as session:
        assert (
            session.scalar(
                select(Artifact.id).where(
                    Artifact.session_id == project["session_id"],
                    Artifact.role == "sound_mix.audio",
                )
            )
            is None
        )

    canceled = domain.create_session("audiobook", 16000, with_takes=True)
    domain.add_cue(
        canceled,
        {"kind": "before_segment", "segment_id": canceled["segment_ids"][1]},
        {"mode": "insert", "fade_in_ms": 0, "fade_out_ms": 0},
    )
    cancel_event = threading.Event()
    cancel_event.set()
    with pytest.raises(MediaProcessCancelled, match="canceled"):
        _render(domain, canceled, cancel_event=cancel_event)
    with domain.database.snapshot_session() as session:
        assert (
            session.scalar(
                select(Artifact.id).where(
                    Artifact.session_id == canceled["session_id"],
                    Artifact.role == "sound_mix.audio",
                )
            )
            is None
        )


@pytest.mark.parametrize("changed_pin", ["base", "variant"])
def test_changed_base_or_variant_pin_cannot_publish(
    domain: SoundMixDomain,
    changed_pin: str,
) -> None:
    project = domain.audiobook
    domain.add_cue(
        project,
        {"kind": "before_segment", "segment_id": project["segment_ids"][1]},
        {"mode": "insert", "fade_in_ms": 0, "fade_out_ms": 0},
    )
    mutated = False

    def change_pin(_fraction: float, detail: str) -> None:
        nonlocal mutated
        if mutated or detail != "Normalizing base audio":
            return
        mutated = True
        artifact_id = project["base"].id if changed_pin == "base" else domain.effect_artifact_id
        with domain.database.immediate_session() as session:
            artifact = session.get(Artifact, artifact_id)
            assert artifact is not None
            artifact.content_hash = "f" * 64

    with pytest.raises(ValueError, match="inputs changed"):
        _render(domain, project, progress=change_pin)
    assert mutated
    with domain.database.snapshot_session() as session:
        assert (
            session.scalar(
                select(Artifact.id).where(
                    Artifact.session_id == project["session_id"],
                    Artifact.role == "sound_mix.audio",
                )
            )
            is None
        )


def test_stale_plan_cannot_publish_and_post_commit_cancel_keeps_file(
    domain: SoundMixDomain,
) -> None:
    project = domain.audiobook
    cue_id = domain.add_cue(
        project,
        {"kind": "before_segment", "segment_id": project["segment_ids"][1]},
        {"mode": "insert", "fade_in_ms": 0, "fade_out_ms": 0},
    )
    called = False

    def change_plan(_fraction: float, detail: str) -> None:
        nonlocal called
        if called or detail != "Normalizing base audio":
            return
        called = True
        with domain.database.immediate_session() as session:
            domain.service.project_sounds.update_in_session(
                session,
                project["session_id"],
                cue_id,
                {
                    "expected_revision": 1,
                    "playback": {
                        "mode": "insert",
                        "gain_db": -3.0,
                        "fade_in_ms": 0,
                        "fade_out_ms": 0,
                    },
                },
            )

    with pytest.raises(ValueError, match="inputs changed"):
        _render(domain, project, progress=change_plan)
    assert called
    with domain.database.snapshot_session() as session:
        assert (
            session.scalar(
                select(Artifact.id).where(
                    Artifact.session_id == project["session_id"],
                    Artifact.role == "sound_mix.audio",
                )
            )
            is None
        )

    # The plan is current again; cancellation after commit must preserve output.
    event_set = threading.Event()

    def late_cancel(_fraction: float, detail: str) -> None:
        if detail == "Sound mix ready":
            event_set.set()

    mixed = _render(domain, project, progress=late_cancel, cancel_event=event_set)
    path = domain.paths.managed_path(mixed.relative_path)
    assert event_set.is_set()
    assert path.is_file()
    assert sha256_file(path) == mixed.content_hash


def test_invalidation_stales_mix_and_export_descendants_only(domain: SoundMixDomain) -> None:
    project = domain.audiobook
    domain.add_cue(
        project,
        {"kind": "before_segment", "segment_id": project["segment_ids"][1]},
        {"mode": "insert", "fade_in_ms": 0, "fade_out_ms": 0},
    )
    mixed = _render(domain, project)
    export_path = domain.paths.sessions / mixed.session_id / "export.wav"
    _write_pcm(export_path, 24000, 300)
    export = domain.artifacts.register(
        export_path,
        kind="audio",
        role="finalized_export",
        session_id=project["session_id"],
        parent_ids=[mixed.id],
    )
    dry_path = domain.paths.sessions / mixed.session_id / "dry.wav"
    _write_pcm(dry_path, 16000, 200)
    dry = domain.artifacts.register(
        dry_path,
        kind="audio",
        role="assembled_audio",
        session_id=project["session_id"],
    )
    with domain.database.immediate_session() as session:
        assembly = OutputAssembly(
            session_id=project["session_id"],
            artifact_id=dry.id,
            status="completed",
        )
        session.add(assembly)
        session.flush()
        assembly_id = assembly.id
        take_before = session.get(AudioTake, project["take_ids"][0]).status
        assert invalidate_sound_mixes(session, project["session_id"]) == 1
    with domain.database.snapshot_session() as session:
        assert session.get(Artifact, mixed.id).state == "stale"
        assert session.get(Artifact, export.id).state == "stale"
        assert session.get(Artifact, dry.id).state == "current"
        assert session.get(OutputAssembly, assembly_id).status == "completed"
        assert session.get(AudioTake, project["take_ids"][0]).status == take_before


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is unavailable")
@pytest.mark.parametrize(
    ("suffix", "extra_frames", "accepted"),
    [
        (".m4b", 0, True),
        (".mp3", -1500, True),
        (".mp3", 6000, False),
        (".mp3", -6000, False),
        (".wav", 100, False),
        (".flac", 100, False),
    ],
)
def test_only_the_padding_of_a_lossy_codec_is_evened_out(
    domain: SoundMixDomain, suffix: str, extra_frames: int, accepted: bool
) -> None:
    project = domain.audiobook
    domain.add_cue(
        project,
        {"kind": "after_segment", "segment_id": project["segment_ids"][1]},
        {"mode": "insert", "fade_in_ms": 0, "fade_out_ms": 0},
    )
    source = project["base_path"].with_name("longer.wav")
    _write_pcm(source, 16000 + extra_frames, 100)
    path = project["base_path"].with_name(f"assembly{suffix}")
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(source)]
        + (["-f", "mp4"] if suffix == ".m4b" else [])
        + [str(path)],
        check=True,
    )
    project["base"] = domain.artifacts.register(
        path,
        kind="audio",
        role="assembled_audio",
        session_id=project["session_id"],
        metadata=dict(project["base"].metadata_json),
    )
    if not accepted:
        with pytest.raises(ValueError, match="Audio timing mismatch"):
            _render(domain, project)
        return
    mixed = domain.paths.managed_path(_render(domain, project).relative_path)
    samples = _read_values(mixed)
    assert len(samples) == 24000
    # The sound follows the last frame of the speech exactly.
    assert samples[16000:] == [500] * 8000
    if extra_frames < 0:
        assert samples[15900:16000] == [0] * 100


def _finished(domain: SoundMixDomain, session_id: str, **values: Any) -> None:
    with domain.database.immediate_session() as session:
        owner = job_creation_ownership(session, session_id=session_id)
        values.setdefault("finished_at", utcnow())
        session.add(
            Job(
                session_id=session_id,
                workspace_id=owner.workspace_id,
                project_id=owner.project_id,
                **values,
            )
        )


def test_an_assembly_error_stays_with_the_sounds_it_was_about(domain: SoundMixDomain) -> None:
    project = domain.create_session("audiobook", 16000, with_takes=True)
    mode = {"mode": "insert", "fade_in_ms": 0, "fade_out_ms": 0}
    domain.add_cue(
        project, {"kind": "before_segment", "segment_id": project["segment_ids"][1]}, mode
    )
    session_id, base_id = project["session_id"], project["base"].id
    failed_on = domain.service.get_status(session_id, base_id)["sound_plan_id"]
    # The sound is corrected before the assembly that failed on it is recorded as done.
    domain.add_cue(
        project,
        {"kind": "after_segment", "segment_id": project["segment_ids"][1]},
        mode,
        revision=1,
    )
    result = {"artifact_id": base_id, "sound_mix_error": "The bell has no place."}
    _finished(
        domain,
        session_id,
        kind="generation.assemble",
        status="succeeded",
        result_json={**result, "sound_mix_plan_id": failed_on},
    )
    assert domain.service.get_status(session_id, base_id)["error"] is None


def test_a_finished_book_gets_its_sounds_from_the_real_renderer(domain: SoundMixDomain) -> None:
    """As the worker does it: a stand-in would take arguments that the renderer refuses."""
    project = domain.create_session("audiobook", 16000, with_takes=True)
    mode = {"mode": "insert", "fade_in_ms": 0, "fade_out_ms": 0}
    domain.add_cue(
        project, {"kind": "before_segment", "segment_id": project["segment_ids"][1]}, mode
    )

    def no_folder(*_args: str) -> Path:
        raise AssertionError("Mixing sounds needs no folder of its own.")

    def record(session_id: str) -> SessionRecord:
        with domain.database.session() as session:
            return session.get_one(SessionRecord, session_id)

    context = OutputWorkflowContext(
        database=domain.database,
        paths=domain.paths,
        artifacts=domain.artifacts,
        _resolve_input=domain.artifacts.resolve,
        _session_dir=no_folder,
        _session_record=record,
        _operation_dir=no_folder,
        _render_sound_mix=domain.service.render_for_artifact,
    )
    finished = finish_sound_assembly(
        context,
        {"artifact_id": project["base"].id},
        {"settings": {}},
        lambda _fraction, _detail: None,
        threading.Event(),
    )
    assert finished["sound_mix_status"] == "ready"
    _mix, path = domain.artifacts.resolve(finished["sound_mix_artifact_id"])
    assert _frames(path) == 24000


def test_a_new_mix_that_failed_is_said_beside_the_older_one(domain: SoundMixDomain) -> None:
    project = domain.create_session("audiobook", 16000, with_takes=True)
    domain.add_cue(
        project,
        {"kind": "before_segment", "segment_id": project["segment_ids"][1]},
        {"mode": "insert", "fade_in_ms": 0, "fade_out_ms": 0},
    )
    session_id, base_id = project["session_id"], project["base"].id
    prepared = domain.service.prepare(session_id, base_id)

    def mix(name: str) -> None:
        path = domain.paths.artifacts / name
        _write_pcm(path, 8000, 1000)
        domain.artifacts.register(
            path,
            kind="audio",
            role="sound_mix.audio",
            session_id=session_id,
            metadata={
                "sound_mix": {
                    "sound_plan_id": prepared.sound_plan_id,
                    "base_artifact_id": base_id,
                }
            },
        )

    def status() -> tuple[str, str | None, str | None]:
        found = domain.service.get_status(session_id, base_id)
        return found["status"], found["error"], found.get("last_error")

    mix("older.wav")
    assert status() == ("ready", None, None)
    _finished(
        domain,
        session_id,
        kind="sound.mix",
        status="failed",
        payload_json=dict(prepared.payload),
        error_message="The bell cannot be read.",
    )
    assert status() == ("ready", None, "The bell cannot be read.")
    with domain.database.immediate_session() as session:
        for artifact in session.scalars(select(Artifact).where(Artifact.role == "sound_mix.audio")):
            artifact.state = "stale"
    assert status() == ("stale", None, "The bell cannot be read.")
    mix("newer.wav")
    assert status() == ("ready", None, None)
