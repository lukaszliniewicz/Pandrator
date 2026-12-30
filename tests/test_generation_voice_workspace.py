"""Persisted generation ownership using migrated scratch data and fake providers."""

from __future__ import annotations

import base64
import json
import threading
import wave
from dataclasses import dataclass, replace
from unittest.mock import Mock

import pytest
from pydub import AudioSegment

from pandrator.logic import tts_handler
from pandrator.runtime import DataPaths
from pandrator.web.accounts.execution_actor import (
    HostActor,
    UserActor,
    execution_actor_scope,
)
from pandrator.web.accounts.identity import initial_personal_workspace
from pandrator.web.accounts.models import Workspace
from pandrator.web.artifacts.artifacts import ArtifactService
from pandrator.web.cast import plan_blocks
from pandrator.web.cast.generation_cast_runtime import resolve_binding
from pandrator.web.cast.generation_controls import get_generation_controls, save_generation_controls
from pandrator.web.db.database import Database
from pandrator.web.db.models import (
    Artifact,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    GenerationSegment,
    Voice,
    VoiceSample,
)
from pandrator.web.generation.generation_recast import _effective
from pandrator.web.generation.generation_start_preparation import snapshot_guard
from pandrator.web.plans import generation_audio_identity
from pandrator.web.plans.generation_audio_identity import (
    IDENTITY_KEY,
    AudioIdentityContext,
    _material_settings,
    identity_for_storage,
    identity_matches,
    stored_take_reuse_reason,
)
from pandrator.web.sessions.sessions import SessionService
from pandrator.web.settings.settings_policy import stable_hash
from pandrator.web.workflow.workflow_handlers import WorkflowHandlers
from tests.web_test_support import prepare_web_test_data_root


@dataclass
class Case:
    database: Database
    paths: DataPaths
    handlers: WorkflowHandlers
    owners: list[str]
    sessions: list[str]
    revisions: list[str]
    segments: list[str]
    voices: list[str]
    artifacts: list[Artifact]


@pytest.fixture
def case(tmp_path):
    paths = prepare_web_test_data_root(tmp_path / "generation")
    database = Database(paths.database)
    handlers = WorkflowHandlers(database, paths)
    artifacts = ArtifactService(database, paths)
    owners, sessions, revisions, segments, voices, samples = [], [], [], [], [], []
    with database.session() as session:
        for name in ("alpha", "beta"):
            owner = Workspace(kind="team", name=name, state="active")
            session.add(owner)
            session.flush()
            owners.append(owner.id)
        owners.append(initial_personal_workspace(session).id)
    for index, owner in enumerate(owners):
        record = SessionService(database).create(f"Session {index}", workspace_id=owner)
        sessions.append(record.id)
        path = paths.voices / f"sample-{index}.wav"
        with wave.open(str(path), "wb") as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(8000)
            stream.writeframes(bytes([index, 0]) * 800)
        artifact = artifacts.register(path, kind="audio", role="voice_sample", workspace_id=owner)
        samples.append(artifact)
        with database.session() as session:
            voice = Voice(
                workspace_id=owner,
                name="Shared",
                metadata_json={
                    "providers": {
                        "audio_cpp": {
                            "status": "ready",
                            "resource_kind": "linked_reference",
                            "voice_id": "shared",
                        },
                        "kobold_qwen": {"status": "ready", "voice_id": "shared"},
                        "silero": {"status": "ready", "voice_id": "shared"},
                    }
                },
            )
            session.add(voice)
            plan = GenerationPlan(session_id=record.id)
            session.add(plan)
            session.flush()
            session.add(
                VoiceSample(
                    workspace_id=owner,
                    voice_id=voice.id,
                    artifact_id=artifact.id,
                    transcript=f"Owner {index}",
                    transcript_reviewed=True,
                )
            )
            revision = GenerationPlanRevision(
                plan_id=plan.id, revision_number=1, content_hash="text"
            )
            session.add(revision)
            session.flush()
            plan.active_revision_id = revision.id
            segment = GenerationSegment(plan_revision_id=revision.id, ordinal=1, text="Test text.")
            session.add(segment)
            session.flush()
            voices.append(voice.id)
            revisions.append(revision.id)
            segments.append(segment.id)
    try:
        yield Case(
            database, paths, handlers, owners, sessions, revisions, segments, voices, samples
        )
    finally:
        database.dispose()


def test_controls_reject_foreign_binding_without_mutation_after_commit(case):
    with case.database.session() as session:
        before = save_generation_controls(
            session,
            case.sessions[0],
            expected_revision=0,
            cast={"narrator": {"voice_id": case.voices[0]}},
        )
    with case.database.session() as session:
        with pytest.raises(ValueError, match="Managed voice does not exist"):
            save_generation_controls(
                session,
                case.sessions[0],
                expected_revision=1,
                characters=[{"id": "new", "display_name": "New"}],
                cast={"narrator": {"voice_id": case.voices[1]}},
            )
    with case.database.session() as session:
        assert get_generation_controls(session, case.sessions[0]) == before
        with pytest.raises(ValueError, match="Managed cast voice no longer exists"):
            resolve_binding(
                session,
                {"voice_id": case.voices[1]},
                {"service": "Silero"},
                workspace_id=case.owners[0],
            )
        assert (
            resolve_binding(
                session,
                {"voice_id": case.voices[0]},
                {"service": "Silero"},
                workspace_id=case.owners[0],
            )["voice"]
            == "shared"
        )
        # A legacy direct call defaults to the solo owner, never a global inventory.
        with pytest.raises(ValueError, match="Managed cast voice no longer exists"):
            resolve_binding(session, {"voice_id": case.voices[0]}, {"service": "Silero"})
        assert resolve_binding(session, {"voice_id": case.voices[2]}, {"service": "Silero"})


def test_identity_initializes_before_cache_and_keeps_legacy_hash_shape(case):
    settings = {"service": "Silero", "model": "v3_en", "voice": "en_0", "language": "en"}
    with case.database.session() as session:
        context = AudioIdentityContext(session, {"tts": settings})
        assert context.workspace_id is None and context.voices == {}
        first = plan_blocks.block_by_id(session, case.segments[0])
        foreign = plan_blocks.block_by_id(session, case.segments[1])
        identity = context.for_segment(first)
        # The stored shape is unchanged; the legacy hashes are comparison-only.
        assert len(identity["legacy_settings_hashes"]) == 2
        assert identity_for_storage(identity) == {
            "schema_version": 1,
            "settings_hash": stable_hash({"tts": _material_settings({"tts": settings}), "rvc": {}}),
            "voice_reference_hash": stable_hash([]),
        }
        assert context.cache
        with pytest.raises(ValueError, match="workspace"):
            context.for_segment(foreign)
        assert context.for_segment(first) == identity
        owner = session.get(Workspace, case.owners[0])
        owner.state = "archived"
        with pytest.raises(ValueError, match="inactive"):
            context.for_segment(first)


def test_recast_inventory_can_initialize_without_performance_compilation(case, monkeypatch):
    with case.database.session() as session:
        context = AudioIdentityContext(session, {"tts": {"service": "Silero"}})
        monkeypatch.setattr(context, "_with_performance", Mock(side_effect=AssertionError))
        context._ensure_segment_workspace(plan_blocks.block_by_id(session, case.segments[0]))
        assert context.workspace_id == case.owners[0]
        assert context.voices == {}
        context._ensure_voice_references()
        assert case.voices[0].casefold() in context.voices
        assert case.voices[1].casefold() not in context.voices
        assert _effective(session, context, {"voice_id": case.voices[0]}, {"service": "Silero"})
        with pytest.raises(ValueError, match="Managed cast voice no longer exists"):
            _effective(session, context, {"voice_id": case.voices[1]}, {"service": "Silero"})


def test_snapshot_guard_excludes_foreign_inventory_and_rejects_wrong_revision(case):
    def guard():
        with case.database.session() as session:
            return snapshot_guard(session, case.sessions[0], case.revisions[0])

    initial = guard()
    with case.database.session() as session:
        session.get(Voice, case.voices[1]).revision += 1
        session.get(Artifact, case.artifacts[1].id).content_hash = "changed-foreign"
    assert guard() == initial
    with case.database.session() as session:
        session.get(Voice, case.voices[0]).revision += 1
    assert guard() != initial
    with case.database.session() as session:
        with pytest.raises(ValueError, match="session"):
            snapshot_guard(session, case.sessions[0], case.revisions[1])


@pytest.mark.parametrize("selected", ["Shared", "shared"])
def test_audio_cpp_callback_scopes_identical_aliases_and_byte_cache(case, selected):
    settings = {"service": "audio_cpp", "voice": selected}
    for index in (0, 1, 2):
        result = case.handlers.voice_references.prepare_audio_cpp(
            settings, workspace_id=case.owners[index]
        )
        assert result["audio_cpp_voice_ref_hash"] == case.artifacts[index].content_hash
        assert result["audio_cpp_reference_text"] == f"Owner {index}"
        assert (
            base64.b64decode(result["audio_cpp_voice_ref"]["data"].split(",")[1])
            == (case.paths.voices / f"sample-{index}.wav").read_bytes()
        )
    assert (
        case.handlers.voice_references.prepare_audio_cpp(settings)["audio_cpp_reference_text"]
        == "Owner 2"
    )
    with case.database.session() as session:
        session.get(Workspace, case.owners[0]).state = "archived"
    with pytest.raises(ValueError, match="inactive"):
        case.handlers.voice_references.prepare_audio_cpp(settings, workspace_id=case.owners[0])


def _qwen_settings(voice="shared"):
    return {"service": "Qwen3 TTS", "model": "Voice Cloning", "speaker": voice}


def test_a_missing_qwen_voice_is_named_and_a_present_one_remembered_per_workspace(
    case, monkeypatch
):
    catalogue = Mock(return_value=[])
    monkeypatch.setattr(tts_handler, "get_kobold_qwen_voice_catalog", catalogue)
    publish = Mock()
    monkeypatch.setattr(case.handlers, "publish_voice", publish)
    verified = set()

    def check(**kwargs):
        case.handlers.voice_references.require_qwen_voice(
            _qwen_settings(), base_url="fake://qwen", verified=verified, **kwargs
        )

    owners = ({"workspace_id": case.owners[0]}, {"workspace_id": case.owners[1]}, {})
    for owner in owners:
        with pytest.raises(
            ValueError, match="no longer has the Qwen voice 'shared'.*Voice Library"
        ):
            check(**owner)
    # A job uses a voice; sending its sample again is for a person to start.
    publish.assert_not_called()
    assert not verified
    catalogue.return_value = [{"id": "shared", "type": "cloned"}]
    catalogue.reset_mock()
    for owner in owners:
        check(**owner)
    assert catalogue.call_count == 3 and len(verified) == 3
    check(**owners[0])
    assert catalogue.call_count == 3
    with case.database.session() as session:
        session.get(Workspace, case.owners[0]).state = "archived"
    with pytest.raises(ValueError, match="inactive"):
        check(**owners[0])


def test_qwen_remote_and_cache_cannot_authorize_known_foreign_alias(case, monkeypatch):
    with case.database.session() as session:
        voice = session.get(Voice, case.voices[1])
        voice.metadata_json = {"providers": {"kobold_qwen": {"voice_id": "foreign-only"}}}
    catalogue = Mock(return_value=[{"id": "foreign-only", "type": "cloned"}])
    monkeypatch.setattr(tts_handler, "get_kobold_qwen_voice_catalog", catalogue)
    publish = Mock()
    monkeypatch.setattr(case.handlers, "publish_voice", publish)
    for verified in (
        set(),
        {"foreign-only", json.dumps([case.owners[0], "foreign-only"], separators=(",", ":"))},
    ):
        with pytest.raises(ValueError, match="unavailable in this workspace"):
            case.handlers.voice_references.require_qwen_voice(
                _qwen_settings("foreign-only"),
                base_url="fake://qwen",
                verified=verified,
                workspace_id=case.owners[0],
            )
    catalogue.assert_not_called()
    publish.assert_not_called()
    # An untracked externally configured voice retains its existing catalogue behavior.
    catalogue.return_value = [{"id": "external", "type": "cloned"}]
    case.handlers.voice_references.require_qwen_voice(
        _qwen_settings("external"),
        base_url="fake://qwen",
        verified=set(),
        workspace_id=case.owners[0],
    )
    catalogue.assert_called_once()
    publish.assert_not_called()


def test_a_guest_reads_the_same_of_every_qwen_voice_that_is_not_there(case, monkeypatch):
    with case.database.session() as session:
        voice = session.get(Voice, case.voices[1])
        voice.metadata_json = {"providers": {"kobold_qwen": {"voice_id": "foreign-only"}}}
    monkeypatch.setattr(tts_handler, "get_kobold_qwen_voice_catalog", Mock(return_value=[]))
    guest = UserActor(
        user_id="owner",
        auth_revision=1,
        subject="project-link:guest",
        principal_kind="project_link",
        scopes=frozenset({"app.read", "app.write"}),
        browser_session_id="guest-session",
    )
    answers = set()
    # In the library, in that of another workspace, and in none.
    for name in ("shared", "foreign-only", "nobody"):
        with execution_actor_scope(guest), pytest.raises(ValueError) as refused:
            case.handlers.voice_references.require_qwen_voice(
                _qwen_settings(name),
                base_url="fake://qwen",
                verified=set(),
                workspace_id=case.owners[0],
            )
        answers.add(str(refused.value))
    [answer] = answers
    assert answer.startswith("This link works with the voices chosen for this project")


@execution_actor_scope(HostActor("pandrator-cli"))
def test_preview_forwards_owner_and_publishes_owned_artifact(case, monkeypatch):
    from pandrator.web.generation import voice_previews

    monkeypatch.setattr(
        voice_previews, "hydrate_tts_settings", lambda _db, _paths, settings, **_kwargs: settings
    )
    prepare = Mock(side_effect=lambda settings, **_kwargs: settings)
    ensure = Mock()
    monkeypatch.setattr(case.handlers.voice_references, "prepare_audio_cpp", prepare)
    monkeypatch.setattr(case.handlers.voice_references, "require_qwen_voice", ensure)
    monkeypatch.setattr(
        case.handlers.tts_providers, "synthesize", Mock(return_value=AudioSegment.silent(40))
    )
    payload = {
        "text": "Preview.",
        "settings": {"service": "Silero"},
        "workspace_id": case.owners[1],
        "_job_id": "same-untrusted-preview-id",
    }
    result = case.handlers.preview_tts_voice(payload, lambda *_args: None, threading.Event())
    assert prepare.call_args.kwargs["workspace_id"] == case.owners[1]
    assert ensure.call_args.kwargs["workspace_id"] == case.owners[1]
    with case.database.session() as session:
        first = session.get(Artifact, result["artifact_id"])
        assert first.workspace_id == case.owners[1]
        first_path = case.paths.managed_path(first.relative_path)
        first_bytes = first_path.read_bytes()

    # A caller-controlled/replayed ID cannot overwrite another owner's preview.
    other = case.handlers.preview_tts_voice(
        {**payload, "workspace_id": case.owners[0]},
        lambda *_args: None,
        threading.Event(),
    )
    with case.database.session() as session:
        second = session.get(Artifact, other["artifact_id"])
        assert second.workspace_id == case.owners[0]
        assert case.paths.managed_path(second.relative_path) != first_path
    assert first_path.read_bytes() == first_bytes

    def archive(*_args, **_kwargs):
        with case.database.session() as session:
            session.get(Workspace, case.owners[1]).state = "archived"
        return AudioSegment.silent(40)

    monkeypatch.setattr(case.handlers.tts_providers, "synthesize", archive)
    with pytest.raises(ValueError, match="inactive"):
        case.handlers.preview_tts_voice(payload, lambda *_args: None, threading.Event())


@pytest.mark.parametrize("batch_size", [1, 2])
@execution_actor_scope(HostActor("pandrator-cli"))
def test_generation_callbacks_receive_persisted_owner(case, monkeypatch, batch_size):
    from pandrator.web.generation.workflow_generation_execution import run_generation
    from pandrator.web.plans import speech_plan_workspace

    class ReachedScopedCallback(Exception):
        pass

    prepare = Mock(side_effect=lambda settings, **_kwargs: settings)
    ensure = Mock(side_effect=ReachedScopedCallback)
    settings = {"service": "Silero", "voice": "en_0", "model": "v3_en"}
    common = {
        "_hydrate_tts_settings": lambda _database, _paths, values, **_kwargs: values,
        "_negotiated_tts_batch_size": lambda *_args, **_kwargs: batch_size,
        "prepare_audio_cpp_voice_reference": prepare,
        "_ensure_qwen_cloned_voice": ensure,
    }
    monkeypatch.setattr(
        speech_plan_workspace, "freeze_speech_snapshot", lambda *_args, **_kwargs: None
    )
    with case.database.session() as session:
        run = GenerationRun(
            session_id=case.sessions[1],
            plan_revision_id=case.revisions[1],
            settings_snapshot_json={"tts": settings, "speech_plan_frozen": True},
        )
        session.add(run)
        session.flush()
        run_id = run.id
    context = replace(
        case.handlers._generation_execution_context(),
        **common,
        _voiceover_second_pass=lambda *_args, **_kwargs: None,
    )

    with pytest.raises(ReachedScopedCallback):
        run_generation(
            context, {"generation_run_id": run_id}, lambda *_args: None, threading.Event()
        )
    assert prepare.call_args.kwargs["workspace_id"] == case.owners[1]
    assert ensure.call_args.kwargs["workspace_id"] == case.owners[1]


@execution_actor_scope(HostActor("pandrator-cli"))
def test_invalid_roots_fail_before_identity_cache_and_generation_hydration(case, monkeypatch):
    from pandrator.web.access.contracts import AccessDenied
    from pandrator.web.generation.workflow_generation_execution import run_generation
    from pandrator.web.plans import speech_plan_workspace

    class ReachedHydration(Exception):
        pass

    with case.database.session() as session:
        context = AudioIdentityContext(session, {"tts": {"service": "Silero"}})
        context.cache[("", "", "")] = {"cached": True}
        segment = GenerationSegment(plan_revision_id="missing", ordinal=1, text="Missing root.")
        with pytest.raises(ValueError, match="speech plan"):
            context.for_segment(segment)

    monkeypatch.setattr(
        speech_plan_workspace, "freeze_speech_snapshot", lambda *_args, **_kwargs: None
    )

    def queued_run(sequence_number: int) -> str:
        with case.database.session() as session:
            run = GenerationRun(
                session_id=case.sessions[0],
                plan_revision_id=case.revisions[0],
                sequence_number=sequence_number,
                settings_snapshot_json={
                    "tts": {"service": "Silero", "voice": "en_0", "model": "v3_en"},
                    "speech_plan_frozen": True,
                },
            )
            session.add(run)
            session.flush()
            return run.id

    hydrate = Mock(side_effect=ReachedHydration)
    execution = replace(
        case.handlers._generation_execution_context(),
        _hydrate_tts_settings=hydrate,
        _voiceover_second_pass=lambda *_args, **_kwargs: None,
    )

    def run(run_id: str) -> None:
        run_generation(
            execution, {"generation_run_id": run_id}, lambda *_args: None, threading.Event()
        )

    # Control: in an active workspace the run gets as far as provider hydration.
    active_run, archived_run = queued_run(1), queued_run(2)
    with pytest.raises(ReachedHydration):
        run(active_run)
    hydrate.reset_mock()
    with case.database.session() as session:
        session.get(Workspace, case.owners[0]).state = "archived"
    # The runner proves the run's workspace first, so an archived one is
    # denied before any provider secret is hydrated.
    with pytest.raises(AccessDenied):
        run(archived_run)
    hydrate.assert_not_called()


def test_freeze_and_render_preview_pass_the_persisted_session_owner(case, monkeypatch):
    from pandrator.web.cast import generation_voice_references
    from pandrator.web.cast.generation_cast_runtime import (
        freeze_cast_snapshot,
        preview_render_parts,
    )

    original_index = generation_voice_references.voice_reference_index
    index = Mock(wraps=original_index)
    monkeypatch.setattr(generation_voice_references, "voice_reference_index", index)
    settings = {"service": "Silero", "casting_enabled": True, "voice": "en_0"}
    with case.database.session() as session:
        segment = plan_blocks.block_by_id(session, case.segments[1])
        segment.voice_id = case.voices[1]
        snapshot = {}
        freeze_cast_snapshot(session, case.revisions[1], snapshot, settings)
        assert index.call_args.kwargs["workspace_id"] == case.owners[1]
        assert snapshot["generation_control_snapshot"]["resolved_bindings"]
        assert preview_render_parts(
            session, case.sessions[1], segment.text, segment.id, settings, None
        )
        segment.voice_id = case.voices[0]
        with pytest.raises(ValueError, match="Managed cast voice no longer exists"):
            freeze_cast_snapshot(session, case.revisions[1], {}, settings)
        with pytest.raises(ValueError, match="Managed cast voice no longer exists"):
            preview_render_parts(
                session, case.sessions[1], segment.text, segment.id, settings, None
            )


def test_audio_cpp_identity_resolves_own_sample_for_identical_alias(case):
    snapshot = {"tts": {"service": "audio_cpp", "voice": "Shared"}}
    with case.database.session() as session:
        contexts = [AudioIdentityContext(session, snapshot) for _ in (0, 1)]
        identities = [
            context.for_segment(plan_blocks.block_by_id(session, case.segments[index]))
            for index, context in enumerate(contexts)
        ]
        assert identities[0]["voice_reference_hash"] != identities[1]["voice_reference_hash"]
        assert identities[0]["settings_hash"] == identities[1]["settings_hash"]
        assert all(
            set(identity_for_storage(identity))
            == {"schema_version", "settings_hash", "voice_reference_hash"}
            for identity in identities
        )


@pytest.mark.parametrize("service", ["audio_cpp", "silero"])
def test_a_reader_without_the_library_does_not_see_recordings_as_changed(
    case, monkeypatch, service
):
    """A guest with a project link learns nothing of the library, not even that a voice changed."""
    from pandrator.web.access.contracts import WorkspaceNotFound
    from pandrator.web.cast import generation_voice_references as references

    def identity(index=0, voice="Shared"):
        with case.database.session() as session:
            context = AudioIdentityContext(session, {"tts": {"service": service, "voice": voice}})
            return context.for_segment(plan_blocks.block_by_id(session, case.segments[index]))

    def verdict(stored, expected):
        return stored_take_reuse_reason(
            "completed",
            "completed",
            "current",
            {IDENTITY_KEY: identity_for_storage(stored)},
            expected,
        )

    owner = identity()
    assert verdict({**owner, "voice_reference_hash": "0" * 64}, owner) == "voice_reference_changed"

    def closed(*_args):
        raise WorkspaceNotFound()

    monkeypatch.setattr(references, "require_current_voice_library_read", closed)
    monkeypatch.setattr(generation_audio_identity, "require_current_voice_library_read", closed)
    guest, other = identity(), identity(voice="Nobody")
    assert guest["voice_reference_hash"] == other["voice_reference_hash"]
    # Both ways: what the owner recorded for the guest, and what the guest records for the owner.
    assert verdict(owner, guest) == verdict(guest, owner) == "reusable"
    assert identity_matches(guest, owner) and identity_matches(owner, guest)
    assert verdict(owner, other) == "generation_settings_changed"
