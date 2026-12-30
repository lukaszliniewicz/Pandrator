"""Casting reaches the real generation runner without splitting logical takes."""

import shutil
import threading
import xml.etree.ElementTree as ET
from copy import deepcopy
from unittest.mock import patch

import pytest
from pydub import AudioSegment
from sqlalchemy import select

from pandrator.logic.speech_markup import parse_speech_markup
from pandrator.logic.speech_performance import compile_performance
from pandrator.web.cast import plan_blocks
from pandrator.web.cast.generation_cast_runtime import combine_source_markup
from pandrator.web.cast.generation_controls import (
    get_generation_controls,
    save_generation_controls,
)
from pandrator.web.db import models as m
from pandrator.web.plans.generation_audio_identity import AudioIdentityContext
from pandrator.web.projects.identity import session_project
from pandrator.web.providers.tts_providers import TtsBatchResult, TtsCapabilities
from tests.test_performance_plans import adopt, create, get
from tests.test_performance_plans import case as case


def test_cast_design_description_keeps_general_delivery_direction(monkeypatch):
    from pandrator.web.cast import generation_cast_runtime as runtime

    monkeypatch.setattr(
        runtime,
        "resolve_capabilities",
        lambda *_args: {"voice_design": True, "model": "design-model"},
    )
    binding = {"voice_description": "An older resonant voice."}
    settings = {
        "service": "audio_cpp",
        "model": "design-model",
        "generation_prompt": "Read quietly.",
    }
    resolved = runtime.resolve_binding(None, binding, settings)
    applied = runtime.apply_resolved_binding(
        binding, settings, {runtime._binding_key(binding): resolved}
    )
    assert applied["generation_prompt"] == "An older resonant voice.\nRead quietly."
    assert applied["openai_audio_instructions"] == applied["generation_prompt"]


def test_cast_voice_replaces_legacy_provider_id_and_narrator_reference():
    from pandrator.web.cast import generation_cast_runtime as runtime

    binding = {"voice": "character-provider-id"}
    settings = {
        "voice": "narrator",
        "speaker": "narrator",
        "elevenlabs_voice_id": "narrator",
        "audio_cpp_voice_ref": "narrator-waveform",
        "audio_cpp_reference_text": "Narrator reference.",
    }
    applied = runtime.apply_resolved_binding(
        binding, settings, {runtime._binding_key(binding): binding}
    )
    assert (
        applied["voice"]
        == applied["speaker"]
        == applied["elevenlabs_voice_id"]
        == "character-provider-id"
    )
    assert "audio_cpp_voice_ref" not in applied
    assert "audio_cpp_reference_text" not in applied


def test_strict_single_voice_skips_inactive_binding_and_alternate_voice():
    from pandrator.web.cast.generation_cast_runtime import apply_segment_voice

    base_tts = {
        "voice_mode_version": 1,
        "casting_enabled": False,
        "voice": "BaseVoice",
        "speaker": "BaseVoice",
        "language": "en",
    }
    snapshot = {
        "tts": base_tts,
        "selected_segment_override": {
            "tts": {
                "voice": "AlternateVoice",
                "speaker": "AlternateVoice",
                "voice_id": "inactive-alternate",
                "language": "pl",
            }
        },
        "generation_control_snapshot": {
            "segments": {"segment-1": {"voice_binding": {"voice_id": "deleted-block-voice"}}},
            "resolved_bindings": {},
        },
    }
    settings = {
        **base_tts,
        "voice": "AlternateVoice",
        "speaker": "AlternateVoice",
        "voice_id": "inactive-alternate",
        "language": "pl",
        "generation_prompt": "Keep this delivery setting.",
    }

    result = apply_segment_voice(settings, snapshot, "segment-1")

    assert result["voice"] == result["speaker"] == "BaseVoice"
    assert result["language"] == "pl"
    assert result["generation_prompt"] == "Keep this delivery setting."
    assert "voice_id" not in result
    assert result["voice_mode_version"] == 1
    assert result["casting_enabled"] is False


def test_legacy_and_multivoice_segment_bindings_keep_existing_precedence():
    from pandrator.web.cast.generation_cast_runtime import (
        _binding_key,
        apply_segment_voice,
    )

    legacy_snapshot = {
        "tts": {"voice_mode_version": 0, "casting_enabled": False},
        "selected_segment_override": {"tts": {"voice": "AlternateVoice"}},
        "generation_control_snapshot": {},
    }
    legacy = apply_segment_voice(
        {"voice": "AlternateVoice", "casting_enabled": False},
        legacy_snapshot,
        "segment-1",
    )
    assert legacy["voice"] == "AlternateVoice"

    binding = {"voice": "BlockVoice"}
    multivoice_snapshot = {
        "tts": {"voice_mode_version": 1, "casting_enabled": True},
        "selected_segment_override": {"tts": {"voice": "AlternateVoice"}},
        "generation_control_snapshot": {
            "segments": {"segment-1": {"voice_binding": binding}},
            "resolved_bindings": {_binding_key(binding): binding},
        },
    }
    multi = apply_segment_voice(
        {"voice": "AlternateVoice", "casting_enabled": True},
        multivoice_snapshot,
        "segment-1",
    )
    assert multi["voice"] == "BlockVoice"


@pytest.mark.parametrize("session_identity_present", [False, True])
@pytest.mark.parametrize("selected_tts", [None, {"language": "pl"}, {"voice": "Alternate"}])
def test_strict_single_voice_restores_complete_session_identity(
    session_identity_present, selected_tts
):
    from pandrator.web.cast.generation_cast_runtime import apply_segment_voice

    identity_keys = (
        "voice",
        "speaker",
        "voice_id",
        "voice_description",
        "voice_name",
        "elevenlabs_voice_id",
        "_cast_voice_id",
        "audio_cpp_voice_ref",
        "audio_cpp_voice_ref_hash",
        "audio_cpp_reference_text",
    )
    base = {"voice_mode_version": 1, "casting_enabled": False}
    if session_identity_present:
        base.update({key: f"session-{key}" for key in identity_keys})
        base["audio_cpp_voice_ref"] = {"artifact_id": "session-reference"}
    snapshot = {
        "tts": base,
        "generation_control_snapshot": {
            "segments": {"segment-1": {"voice_binding": {"voice": "Stored"}}},
            "resolved_bindings": {},
        },
    }
    if selected_tts is not None:
        snapshot["selected_segment_override"] = {"tts": selected_tts}
    before = deepcopy(snapshot)
    unrelated = {
        "service": "audio_cpp",
        "provider_id": "alternate-provider",
        "model": "alternate-model",
        "language": "pl",
        "target_language": "pl",
        "performance_enabled": True,
        "generation_prompt": "Read quietly.",
    }
    settings = {
        **base,
        **unrelated,
        **{key: f"stored-{key}" for key in identity_keys},
    }

    result = apply_segment_voice(settings, snapshot, "segment-1")

    for key in identity_keys:
        if session_identity_present:
            assert result[key] == base[key]
        else:
            assert key not in result
    assert {key: result[key] for key in unrelated} == unrelated
    assert result["voice_mode_version"] == 1
    assert result["casting_enabled"] is False
    assert snapshot == before
    if session_identity_present:
        result["audio_cpp_voice_ref"]["artifact_id"] = "changed"
        assert snapshot == before


def test_strict_single_alternate_start_freezes_without_resolving_inactive_cast(case):
    """Starting an alternate take does not resolve a stored strict-mode cast."""
    from pandrator.web.cast.generation_rendering import is_strict_single_voice

    sid = case["segment_ids"][0]
    with case["services"]["database"].session() as session:
        inactive = m.Voice(
            workspace_id=session_project(session, case["session_id"]).workspace_id,
            name="Inactive managed voice",
            metadata_json={},
        )
        session.add(inactive)
        session.flush()
        segment = plan_blocks.block_by_id(session, sid)
        segment.voice_id = inactive.id
        segment.voice = "Stored block voice"

    workspace_settings = case["services"]["workspace_settings"]
    current = workspace_settings.get(case["session_id"], "tts")
    workspace_settings.update(
        case["session_id"],
        "tts",
        current["revision"],
        {
            **current["effective"],
            "voice_mode_version": 1,
            "casting_enabled": False,
            "voice": "BaseVoice",
            "speaker": "BaseVoice",
            "performance_enabled": False,
            "service": "gemini",
            "model": "gemini-2.5-flash-tts",
        },
    )

    started = case["services"]["generation"].start(
        case["session_id"],
        segment_ids=[sid],
        selected_segment_override={
            "tts": {
                "voice": "AlternateVoice",
                "speaker": "AlternateVoice",
                "voice_id": inactive.id,
                "elevenlabs_voice_id": "Alternate provider identity",
                "audio_cpp_voice_ref": "Alternate reference",
                "audio_cpp_reference_text": "Alternate reference text.",
                "casting_enabled": True,
                "language": "pl",
                "model": "gemini-2.5-pro-tts",
            }
        },
    )

    with case["services"]["database"].session() as session:
        run = session.get(m.GenerationRun, started["id"])
        snapshot = run.settings_snapshot_json
        frozen = snapshot["generation_control_snapshot"]
        stored_segment = plan_blocks.block_by_id(session, sid)
        payload = deepcopy(session.get(m.Job, started["job_id"]).payload_json)

    assert stored_segment.voice_id == inactive.id
    assert snapshot["tts"]["voice_mode_version"] == 1
    assert snapshot["tts"]["casting_enabled"] is False
    assert snapshot["tts"]["voice"] == "BaseVoice"
    assert snapshot["tts"]["language"] == "pl"
    assert "voice" not in snapshot["selected_segment_override"]["tts"]
    assert "casting_enabled" not in snapshot["selected_segment_override"]["tts"]
    assert snapshot["selected_segment_override"]["tts"]["language"] == "pl"
    assert frozen["segments"][sid]["voice_binding"] == {"voice_id": inactive.id}
    assert frozen["resolved_bindings"] == {}
    assert is_strict_single_voice(snapshot["tts"])

    handlers = case["services"]["workflow_handlers"]
    requests = []

    def synthesize(text, settings, **kwargs):
        requests.append(deepcopy(settings))
        return AudioSegment.silent(duration=20)

    with patch.object(handlers.tts_providers, "synthesize", side_effect=synthesize):
        handlers.run_generation(
            payload,
            lambda *_: None,
            threading.Event(),
        )
    assert len(requests) == 1
    assert requests[0]["voice"] == requests[0]["speaker"] == "BaseVoice"
    assert requests[0]["language"] == "pl"
    assert requests[0]["service"] == "Google Gemini"
    assert requests[0]["model"] == "gemini-2.5-pro-tts"
    for key in (
        "voice_id",
        "elevenlabs_voice_id",
        "audio_cpp_voice_ref",
        "audio_cpp_reference_text",
    ):
        assert key not in requests[0]
    with case["services"]["database"].session() as session:
        # Only the selected block was requested from this three-block plan.
        assert session.get(m.GenerationRun, started["id"]).status == "partial"
        stored = plan_blocks.block_by_id(session, sid)
        assert stored.status == "completed"
        assert stored.voice == "Stored block voice"
        assert stored.voice_id == inactive.id


@pytest.mark.parametrize(("voice_mode_version", "casting_enabled"), [(0, False), (1, True)])
def test_legacy_and_multivoice_alternate_start_keeps_alternate_voice(
    case, voice_mode_version, casting_enabled
):
    sid = case["segment_ids"][0]
    workspace_settings = case["services"]["workspace_settings"]
    current = workspace_settings.get(case["session_id"], "tts")
    workspace_settings.update(
        case["session_id"],
        "tts",
        current["revision"],
        {
            **current["effective"],
            "voice_mode_version": voice_mode_version,
            "casting_enabled": casting_enabled,
            "voice": "BaseVoice",
            "speaker": "BaseVoice",
            "performance_enabled": False,
        },
    )

    started = case["services"]["generation"].start(
        case["session_id"],
        segment_ids=[sid],
        selected_segment_override={"tts": {"voice": "AlternateVoice"}},
    )

    with case["services"]["database"].session() as session:
        run = session.get(m.GenerationRun, started["id"])
        snapshot = run.settings_snapshot_json

    assert snapshot["tts"]["voice_mode_version"] == voice_mode_version
    assert snapshot["tts"]["casting_enabled"] is casting_enabled
    assert snapshot["tts"]["voice"] == "AlternateVoice"
    assert snapshot["selected_segment_override"]["tts"]["voice"] == "AlternateVoice"


@pytest.mark.parametrize(
    "model", ["qwen3_tts_1_7b_customvoice_q8_0", "qwen3_tts_1_7b_voicedesign_q8_0"]
)
def test_prebuilt_and_design_models_reject_cloned_cast(model):
    from pandrator.web.cast.generation_cast_runtime import resolve_binding

    with pytest.raises(ValueError, match="cloned cast"):
        resolve_binding(
            None, {"voice_id": "managed-reference"}, {"service": "audio_cpp", "model": model}
        )


def test_customvoice_requires_a_native_speaker():
    from pandrator.web.cast.generation_cast_runtime import resolve_binding

    settings = {"service": "audio_cpp", "model": "qwen3_tts_1_7b_customvoice_q8_0"}
    with pytest.raises(ValueError, match="built-in speaker"):
        resolve_binding(None, {"voice": "My cloned Scrooge"}, settings)
    assert resolve_binding(None, {"voice": "Ryan"}, settings)["voice"] == "Ryan"


def test_preview_service_override_keeps_cast_and_reports_cached_readiness(case):
    plan, _xml = seed_cast(case)
    catalogue = case["services"]["tts_catalogue"]
    with patch.object(
        catalogue,
        "snapshot",
        return_value=({"services": [{"id": "audio_cpp", "available": True, "models": []}]}, 1),
    ) as refresh:
        response = case["post"](
            "/" + plan["id"] + "/preview",
            {
                "segment_id": case["segment_ids"][0],
                "service": "audio_cpp",
                "model": "qwen3_tts_1_7b_base_q8_0",
                "casting_enabled": True,
            },
        )
    assert response.status_code == 200, response.get_json()
    result = response.get_json()
    assert len(result["parts"]) == 3
    assert result["readiness"]["model_available"] is False
    assert result["readiness"]["compilation_only"] is True
    assert result["generation_source"]["plan_revision_id"] == case["revision_id"]
    refresh.assert_called_once()
    assert refresh.call_args.kwargs["refresh"] is False


@pytest.mark.parametrize("cancel_at", ["part", "verification"])
def test_canceled_cast_never_publishes_a_take(case, cancel_at):
    seed_cast(case)
    services = case["services"]
    handlers = services["workflow_handlers"]
    started = services["generation"].start(
        case["session_id"],
        speech_plan_revision_id=case["revision_id"],
        run_override=overrides(),
    )
    event = threading.Event()

    def synthesize(*_args, **_kwargs):
        if cancel_at == "part":
            event.set()
        return AudioSegment.silent(duration=20)

    def verify(*_args, **_kwargs):
        # Simulate an MCP/API cancellation during post-synthesis verification.
        with services["database"].session() as session:
            session.get(m.GenerationRun, started["id"]).cancel_requested = True
        return None

    with (
        patch.object(handlers.tts_providers, "synthesize", side_effect=synthesize),
        patch.object(handlers, "_verification_metadata", side_effect=verify),
    ):
        result = handlers.run_generation(
            {"generation_run_id": started["id"]}, lambda *_args: None, event
        )
    assert result["status"] == "canceled"
    with services["database"].session() as session:
        assert session.get(m.GenerationRun, started["id"]).status == "canceled"
        assert not list(session.scalars(select(m.AudioTake)))
        assert not list(
            session.scalars(select(m.Artifact).where(m.Artifact.role == "generation_take"))
        )
    assert not list(services["paths"].sessions.rglob("tts-*.wav"))


def seed_cast(case):
    db = case["services"]["database"]
    with db.session() as session:
        save_generation_controls(
            session,
            case["session_id"],
            expected_revision=0,
            characters=[{"id": "c-scrooge", "display_name": "Scrooge", "voice_category": "male"}],
            cast={
                "narrator": {"voice": "Kore"},
                "characters": {"c-scrooge": {"voice": "Puck"}},
            },
        )
        segment = plan_blocks.block_by_id(session, case["segment_ids"][0])
        segment.text = "He said, “Bah!” Then left."
    plan = create(case, annotation_format="xml")
    sid = case["segment_ids"][0]
    xml = f'<segment id="{sid}">He said, <dialogue><speaker ref="c-scrooge"><em>cross</em>“Bah!”</speaker></dialogue> Then left.</segment>'
    edited = case["post"](
        "/" + plan["id"],
        {
            "expected_version": plan["version"],
            "items": [{"segment_id": sid, "speech_xml": xml}],
        },
        method="patch",
    )
    assert edited.status_code == 200, edited.get_json()
    return adopt(case, get(case, plan)), xml


def overrides(**extra):
    return {
        "tts": {
            "service": "gemini",
            "model": "gemini-2.5-flash-tts",
            "voice": "Kore",
            "casting_enabled": True,
            "performance_enabled": True,
            "tts_batch_size": 4,
            **extra,
        }
    }


@pytest.mark.parametrize("batch_size", [1, 4])
def test_strict_single_stored_voice_matches_requests_preview_and_identity(case, batch_size):
    from pandrator.web.plans.speech_plan_preview import preview_speech_segment

    services = case["services"]
    database = services["database"]
    handlers = services["workflow_handlers"]
    stored_id = case["segment_ids"][1]
    with database.session() as session:
        segment = plan_blocks.block_by_id(session, stored_id)
        segment.voice = "Puck"
        segment.language = "pl"

    requested = []
    batch_sizes = []

    def synthesize(text, settings, **kwargs):
        requested.append(deepcopy(settings))
        return AudioSegment.silent(duration=20)

    def synthesize_batch(items, *, batch_size, **kwargs):
        batch_sizes.append(batch_size)
        for item in items:
            yield TtsBatchResult(item.id, audio=synthesize(item.text, item.settings))

    capabilities = TtsCapabilities(
        batch_synthesis=True,
        streaming_batch=True,
        max_batch_size=4,
    )
    strict = overrides(
        casting_enabled=False,
        voice_mode_version=1,
        performance_enabled=False,
        tts_batch_size=batch_size,
    )
    with (
        patch.object(handlers.tts_providers, "synthesis_capabilities", return_value=capabilities),
        patch.object(handlers.tts_providers, "synthesize", side_effect=synthesize),
        patch.object(handlers.tts_providers, "synthesize_batch", side_effect=synthesize_batch),
    ):
        started = services["generation"].start(
            case["session_id"],
            speech_plan_revision_id=case["revision_id"],
            run_override=strict,
        )
        handlers.run_generation(
            {"generation_run_id": started["id"]},
            lambda *_: None,
            threading.Event(),
        )
        assert [settings["voice"] for settings in requested] == ["Kore"] * 3
        assert requested[1]["language"] == "pl"
        assert batch_sizes == ([] if batch_size == 1 else [4])
        with database.session() as session:
            run = session.get(m.GenerationRun, started["id"])
            assert run.status == "completed"
            snapshot = deepcopy(run.settings_snapshot_json)
            segment = plan_blocks.block_by_id(session, stored_id)
            assert segment.voice == "Puck"
            context = AudioIdentityContext(session, snapshot)
            assigned_identity = context.for_segment(segment)
            segment.voice = None
            assert context.for_segment(segment) == assigned_identity
            segment.voice = "Puck"
            assert snapshot["generation_audio_identities"][stored_id] == assigned_identity
            # The fixture executes the handler directly rather than a queue worker.
            session.get(m.Job, started["job_id"]).status = "completed"
        preview = preview_speech_segment(
            services,
            case["session_id"],
            revision_id=case["revision_id"],
            segment_id=stored_id,
            generation_run_id=started["id"],
        )
        assert [part["voice"] for part in preview["parts"]] == ["Kore"]

        requested.clear()
        batch_sizes.clear()
        resumed = services["generation"].start(
            case["session_id"],
            speech_plan_revision_id=case["revision_id"],
            run_override=overrides(
                casting_enabled=True,
                voice_mode_version=1,
                performance_enabled=False,
                tts_batch_size=batch_size,
            ),
        )
        handlers.run_generation(
            {"generation_run_id": resumed["id"]},
            lambda *_: None,
            threading.Event(),
        )
        assert [settings["voice"] for settings in requested] == ["Kore", "Puck", "Kore"]
        assert batch_sizes == []
        with database.session() as session:
            assert session.get(m.GenerationRun, resumed["id"]).status == "completed"
            assert plan_blocks.block_by_id(session, stored_id).voice == "Puck"


@pytest.mark.parametrize(
    ("casting_enabled", "voice_mode_version"),
    [(False, 0), (False, 1), (True, 1)],
)
def test_managed_block_voices_reach_provider_and_invalidate_narrator_takes(
    case, casting_enabled, voice_mode_version
):
    services = case["services"]
    database = services["database"]
    handlers = services["workflow_handlers"]
    run_override = overrides(
        casting_enabled=casting_enabled,
        voice_mode_version=voice_mode_version,
        performance_enabled=False,
        tts_batch_size=1,
    )
    with database.session() as session:
        workspace_id = session_project(session, case["session_id"]).workspace_id
        save_generation_controls(
            session, case["session_id"], expected_revision=0, cast={"narrator": {"voice": "Kore"}}
        )
        old_identity = AudioIdentityContext(session, run_override).for_segment(
            plan_blocks.block_by_id(session, case["segment_ids"][1])
        )
        for segment_id, provider_voice in zip(
            case["segment_ids"][1:], ["Puck", "Charon"], strict=True
        ):
            voice = m.Voice(
                workspace_id=workspace_id,
                name=provider_voice,
                metadata_json={
                    "providers": {
                        "gemini": {"status": "ready", "provider_voice_id": provider_voice}
                    }
                },
            )
            session.add(voice)
            session.flush()
            plan_blocks.block_by_id(session, segment_id).voice_id = voice.id
    started = services["generation"].start(
        case["session_id"], speech_plan_revision_id=case["revision_id"], run_override=run_override
    )
    requests = []

    def synthesize(text, settings, **kwargs):
        requests.append(settings["voice"])
        return AudioSegment.silent(duration=20)

    with patch.object(handlers.tts_providers, "synthesize", side_effect=synthesize):
        handlers.run_generation(
            {"generation_run_id": started["id"]}, lambda *_: None, threading.Event()
        )
    expected = (
        ["Kore", "Kore", "Kore"]
        if voice_mode_version == 1 and not casting_enabled
        else ["Kore", "Puck", "Charon"]
    )
    assert requests == expected
    with database.session() as session:
        run = session.get(m.GenerationRun, started["id"])
        assert run.status == "completed"
        identities = run.settings_snapshot_json["generation_audio_identities"]
        assert identities[case["segment_ids"][1]] != old_identity
        takes = list(
            session.scalars(select(m.AudioTake).where(m.AudioTake.generation_run_id == run.id))
        )
        assert len(takes) == 3
        if casting_enabled:
            voices = {}
            for take in takes:
                artifact = session.get(m.Artifact, take.artifact_id)
                voices[take.generation_segment_id] = artifact.metadata_json["render_parts"][0][
                    "voice"
                ]
            assert [voices[key] for key in case["segment_ids"]] == requests


def test_block_binding_overrides_cast_markup_and_is_frozen(case):
    from pandrator.web.cast.generation_cast_runtime import (
        freeze_cast_snapshot,
        segment_render_parts,
    )
    from pandrator.web.cast.generation_rendering import build_render_parts

    settings = overrides(performance_enabled=False)["tts"]
    with case["services"]["database"].session() as session:
        voice = m.Voice(
            workspace_id=session_project(session, case["session_id"]).workspace_id,
            name="Scrooge",
            metadata_json={
                "providers": {"gemini": {"status": "ready", "provider_voice_id": "Puck"}}
            },
        )
        session.add(voice)
        session.flush()
        segment = plan_blocks.block_by_id(session, case["segment_ids"][0])
        segment.voice_id = voice.id
        snapshot = {"tts": settings}
        freeze_cast_snapshot(session, case["revision_id"], snapshot, settings)
        voice.metadata_json = {
            "providers": {"gemini": {"status": "ready", "provider_voice_id": "Charon"}}
        }
        parts = segment_render_parts(settings, snapshot, segment.id, segment.text)
        assert parts[0]["settings"]["voice"] == "Puck"
    xml = '<segment id="s"><narrator>Hello.</narrator></segment>'
    parts = build_render_parts(
        "Hello.",
        settings,
        segment_id="s",
        speech_xml=xml,
        controls={"cast": {"narrator": {"voice": "Kore"}}},
        voice_binding={"voice": "Puck"},
    )
    assert parts[0]["settings"]["voice"] == "Puck"
    assert parts[0]["voice_source"] == "segment"


def test_missing_managed_block_voice_blocks_generation(case):
    with case["services"]["database"].session() as session:
        voice = m.Voice(
            workspace_id=session_project(session, case["session_id"]).workspace_id,
            name="Unpublished character",
            metadata_json={},
        )
        session.add(voice)
        session.flush()
        plan_blocks.block_by_id(session, case["segment_ids"][0]).voice_id = voice.id
    with pytest.raises(ValueError, match="Publish or link"):
        case["services"]["generation"].start(
            case["session_id"],
            speech_plan_revision_id=case["revision_id"],
            run_override=overrides(performance_enabled=False),
        )


def test_generation_snapshot_compilation_does_not_hold_sqlite_writer(case):
    import sqlite3

    from pandrator.web.plans import generation_audio_identity, speech_plan_workspace

    services = case["services"]
    checked = []

    def check_writer_free(original):
        def wrapped(*args, **kwargs):
            with sqlite3.connect(services["database"].path, timeout=0.05) as probe:
                probe.execute("BEGIN IMMEDIATE")
                probe.rollback()
            checked.append(original.__name__)
            return original(*args, **kwargs)

        return wrapped

    with (
        patch.object(
            speech_plan_workspace,
            "freeze_speech_snapshot",
            side_effect=check_writer_free(speech_plan_workspace.freeze_speech_snapshot),
        ),
        patch.object(
            generation_audio_identity,
            "plan_audio_identities",
            side_effect=check_writer_free(generation_audio_identity.plan_audio_identities),
        ),
    ):
        started = services["generation"].start(
            case["session_id"],
            speech_plan_revision_id=case["revision_id"],
            run_override=overrides(performance_enabled=False),
        )
    assert started["status"] == "queued"
    assert checked == ["freeze_speech_snapshot", "plan_audio_identities"]


@pytest.mark.parametrize("change", ["text", "cast", "voice"])
def test_generation_commit_rejects_changed_prepared_inputs(case, change):
    from pandrator.web.settings.settings_policy import RevisionConflict

    services = case["services"]
    with services["database"].session() as session:
        voice = m.Voice(
            workspace_id=session_project(session, case["session_id"]).workspace_id,
            name="Managed block",
            metadata_json={
                "providers": {"gemini": {"status": "ready", "provider_voice_id": "Puck"}}
            },
        )
        session.add(voice)
        session.flush()
        voice_id = voice.id
        plan_blocks.block_by_id(session, case["segment_ids"][0]).voice_id = voice_id
    prepared = services["generation"].prepare_start(
        case["session_id"],
        speech_plan_revision_id=case["revision_id"],
        run_override=overrides(performance_enabled=False),
    )
    with services["database"].session() as session:
        if change == "text":
            plan_blocks.block_by_id(session, case["segment_ids"][0]).text = "Changed words."
        elif change == "cast":
            save_generation_controls(
                session,
                case["session_id"],
                expected_revision=0,
                cast={"narrator": {"voice": "Charon"}},
            )
        else:
            session.get(m.Voice, voice_id).metadata_json = {
                "providers": {"gemini": {"status": "ready", "provider_voice_id": "Charon"}}
            }
    with (
        pytest.raises(RevisionConflict, match="changed while generation"),
        services["database"].immediate_session() as session,
    ):
        services["generation"].start_in_session(session, case["session_id"], prepared=prepared)
    with services["database"].session() as session:
        assert not list(session.scalars(select(m.GenerationRun)))
        assert not list(session.scalars(select(m.Job)))


def test_repeated_cast_binding_is_resolved_once(case):
    from pandrator.web.cast import generation_cast_runtime as runtime

    with case["services"]["database"].session() as session:
        save_generation_controls(
            session, case["session_id"], expected_revision=0, cast={"narrator": {"voice": "Kore"}}
        )
        snapshot = overrides(performance_enabled=False)
        with patch.object(runtime, "resolve_binding", wraps=runtime.resolve_binding) as resolve:
            runtime.freeze_cast_snapshot(session, case["revision_id"], snapshot, snapshot["tts"])
        assert resolve.call_count == 1


def test_distinct_cast_bindings_share_one_catalogue_build(case):
    from pandrator.logic import tts_service_catalogue
    from pandrator.web.cast import generation_cast_runtime as runtime

    with case["services"]["database"].session() as session:
        plan_blocks.block_by_id(session, case["segment_ids"][0]).voice = "Kore"
        plan_blocks.block_by_id(session, case["segment_ids"][1]).voice = "Puck"
        snapshot = overrides(performance_enabled=False)
        with patch.object(
            tts_service_catalogue,
            "_default_service_config_templates",
            wraps=tts_service_catalogue._default_service_config_templates,
        ) as build:
            runtime.freeze_cast_snapshot(session, case["revision_id"], snapshot, snapshot["tts"])
        assert build.call_count == 1


def test_generation_commit_rejects_source_run_swap_with_identical_settings(case):
    from pandrator.web.settings.settings_policy import RevisionConflict

    services = case["services"]
    snapshot = overrides(performance_enabled=False)
    with services["database"].session() as session:
        original = m.GenerationRun(
            session_id=case["session_id"],
            plan_revision_id=case["revision_id"],
            sequence_number=1,
            status="completed",
            settings_snapshot_json=snapshot,
        )
        session.add(original)
        session.flush()
        original_id = original.id
    prepared = services["generation"].prepare_start(
        case["session_id"],
        segment_ids=[case["segment_ids"][0]],
        operation="regenerate",
        speech_plan_revision_id=case["revision_id"],
    )
    assert prepared["snapshot_source_run_id"] == original_id
    with services["database"].session() as session:
        session.add(
            m.GenerationRun(
                session_id=case["session_id"],
                plan_revision_id=case["revision_id"],
                sequence_number=2,
                status="completed",
                settings_snapshot_json=snapshot,
            )
        )
    with (
        pytest.raises(RevisionConflict, match="changed while generation"),
        services["database"].immediate_session() as session,
    ):
        services["generation"].start_in_session(session, case["session_id"], prepared=prepared)
    with services["database"].session() as session:
        assert len(list(session.scalars(select(m.GenerationRun)))) == 2
        assert not list(session.scalars(select(m.Job)))


def test_composite_generation_frozen_cast_and_one_take_per_segment(case):
    plan, xml = seed_cast(case)
    handlers = case["services"]["workflow_handlers"]
    started = case["services"]["generation"].start(
        case["session_id"],
        speech_plan_revision_id=case["revision_id"],
        run_override=overrides(),
    )
    requests = []

    def synthesize(text, settings, **kwargs):
        requests.append((text, settings["voice"], compile_performance(text, settings)))
        if len(requests) == 1:
            with case["services"]["database"].session() as session:
                controls = get_generation_controls(session, case["session_id"])
                controls["cast"]["characters"]["c-scrooge"]["voice"] = "Charon"
                save_generation_controls(
                    session,
                    case["session_id"],
                    expected_revision=controls["revision"],
                    cast=controls["cast"],
                )
        return AudioSegment.silent(duration=20)

    with (
        patch.object(handlers.tts_providers, "synthesize", side_effect=synthesize),
        patch.object(
            handlers.tts_providers,
            "synthesis_capabilities",
            return_value=TtsCapabilities(
                batch_synthesis=True, streaming_batch=True, max_batch_size=4
            ),
        ),
        patch.object(
            handlers.tts_providers,
            "synthesize_batch",
            side_effect=AssertionError("A cast segment must own its parts"),
        ),
    ):
        handlers.run_generation(
            {"generation_run_id": started["id"]}, lambda *args: None, threading.Event()
        )
    assert [voice for _, voice, _ in requests[:3]] == ["Kore", "Puck", "Kore"]
    assert "".join(text for text, _, _ in requests[:3]) == "He said, “Bah!” Then left."
    assert "cross" in requests[1][2].input
    assert "<" not in "".join(item[0] for item in requests)
    with case["services"]["database"].session() as session:
        takes = list(
            session.scalars(
                select(m.AudioTake).where(m.AudioTake.generation_run_id == started["id"])
            )
        )
        assert len(takes) == 3
        first = next(item for item in takes if item.generation_segment_id == case["segment_ids"][0])
        artifact = session.get(m.Artifact, first.artifact_id)
        assert first.duration_ms == 60  # Three raw 20ms provider takes are contiguous.
        render_parts = artifact.metadata_json["render_parts"]
        assert len(render_parts) == 3
        assert [part["silence_before_ms"] for part in render_parts] == [0, 100, 100]
        assert all(part["silence_policy"] == "assembly-v1" for part in render_parts)
        assert all("settings" not in part for part in render_parts)
    # The draft preview sees the current cast; the completed run retained Puck.
    response = case["post"](
        "/" + plan["id"] + "/preview",
        {
            "segment_id": case["segment_ids"][0],
            "speech_xml": xml,
            "casting_enabled": True,
            "service": "gemini",
            "model": "gemini-2.5-flash-tts",
        },
    )
    assert response.status_code == 200, response.get_json()
    assert [part["voice"] for part in response.get_json()["parts"]] == [
        "Kore",
        "Charon",
        "Kore",
    ]


def test_casting_works_without_directions_and_failure_never_publishes_partial_take(
    case,
):
    seed_cast(case)
    handlers = case["services"]["workflow_handlers"]
    started = case["services"]["generation"].start(
        case["session_id"],
        speech_plan_revision_id=case["revision_id"],
        run_override=overrides(performance_enabled=False),
    )
    calls = []

    def synthesize(text, settings, **kwargs):
        calls.append((text, settings))
        assert "_performance" not in settings
        if len(calls) == 2:
            raise RuntimeError("second voice unavailable")
        return AudioSegment.silent(duration=20)

    with (
        patch.object(handlers.tts_providers, "synthesize", side_effect=synthesize),
        patch.object(
            handlers.tts_providers,
            "synthesis_capabilities",
            return_value=TtsCapabilities(),
        ),
    ):
        with pytest.raises(RuntimeError, match="second voice"):
            handlers.run_generation(
                {"generation_run_id": started["id"]},
                lambda *args: None,
                threading.Event(),
            )
    with case["services"]["database"].session() as session:
        assert not list(
            session.scalars(
                select(m.AudioTake).where(m.AudioTake.generation_run_id == started["id"])
            )
        )


def test_only_effective_cast_changes_invalidate_identity(case):
    seed_cast(case)
    settings, _ = case["services"]["workspace_settings"].resolve(
        case["session_id"], run_override=overrides()
    )
    with case["services"]["database"].session() as session:
        first = plan_blocks.block_by_id(session, case["segment_ids"][0])
        other = plan_blocks.block_by_id(session, case["segment_ids"][1])
        old = AudioIdentityContext(session, settings).for_segment(first)
        old_other = AudioIdentityContext(session, settings).for_segment(other)
        from copy import deepcopy

        changed_base = deepcopy(settings)
        changed_base["tts"].update(voice="Unused voice", speaker="Unused voice")
        assert AudioIdentityContext(session, changed_base).for_segment(first) == old
        controls = get_generation_controls(session, case["session_id"])
        controls["characters"][0]["notes"] = "An older man."
        controls["characters"][0]["aliases"] = ["Ebenezer"]
        controls = save_generation_controls(
            session,
            case["session_id"],
            expected_revision=controls["revision"],
            characters=controls["characters"],
        )
        assert AudioIdentityContext(session, settings).for_segment(first) == old
        controls["cast"]["characters"]["c-scrooge"]["voice"] = "Charon"
        save_generation_controls(
            session,
            case["session_id"],
            expected_revision=controls["revision"],
            cast=controls["cast"],
        )
        assert AudioIdentityContext(session, settings).for_segment(first) != old
        assert AudioIdentityContext(session, settings).for_segment(other) == old_other


def test_markup_import_preserves_source_scopes_and_dialogue_pauses(case):
    handlers = case["services"]["workflow_handlers"]
    records = [
        {
            "original_sentence": "“Hello.”",
            "paragraph": "yes",
            "speech_xml": '<segment id="1" boundary_after="dialogue_turn"><dialogue>“Hello.”</dialogue></segment>',
        }
    ]
    revision, ids = handlers._store_generation_plan(
        case["session_id"],
        records,
        settings={"paragraph_silence_ms": 700, "sentence_silence_ms": 120},
    )
    with case["services"]["database"].session() as session:
        segment = plan_blocks.block_by_id(session, ids[0])
        assert segment.silence_after_ms == 120
        assert not segment.paragraph_break_after
        assert f'id="{segment.id}"' in segment.speech_plan_json["speech_xml"]
    xml = combine_source_markup(
        [("One.", '<segment id="1"><em>happy</em>One.</segment>'), ("Two.", None)],
        "combined",
        "One. Two.",
        [],
    )
    assert "<span><em>happy</em>One.</span> <span>Two.</span>" in xml
    with pytest.raises(ValueError, match="no longer matches"):
        combine_source_markup([("One.", None)], "combined", "Rewritten.", [])


def test_passive_xml_only_submission_survives_artifact_and_plan_import(case):
    import json
    import uuid

    database = case["services"]["database"]
    with database.session() as session:
        record = session.get(m.SessionRecord, case["session_id"])
        storage_key = record.storage_key
    path = case["services"]["paths"].sessions / storage_key / "cast-source.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps([{"original_sentence": "Hello."}, {"original_sentence": "Goodbye."}])
    )
    artifact = case["services"]["artifacts"].register(
        path, kind="json", role="prepared_text", session_id=case["session_id"]
    )
    case["services"]["workspace_settings"].update(
        case["session_id"],
        "text",
        0,
        {
            "llm_tts_document_optimization": True,
            "llm_tts_annotation_mode": "speakers",
            "llm_tts_annotation_only": True,
        },
    )

    def post(url, body, key=None):
        return case["client"].post(
            "/api/v1/" + url,
            json=body,
            headers={**case["headers"], "Idempotency-Key": key or str(uuid.uuid4())},
        )

    run = post(
        f"sessions/{case['session_id']}/speech-optimization-dispatch-runs",
        {
            "source_artifact_id": artifact.id,
            "annotation_mode": "speakers",
            "annotation_only": True,
        },
    )
    assert run.status_code == 201, run.get_json()
    claim = post(
        f"speech-optimization-dispatch-runs/{run.get_json()['id']}/claim",
        {"lease_seconds": 900},
    ).get_json()
    assert claim["character_dictionary"]["entries"] == []
    body = {
        "lease_token": claim["lease_token"],
        "character_proposals": [
            {"id": "c-new", "display_name": "Alice", "voice_category": "female"}
        ],
        "result": {
            "kind": "speech_optimization",
            "items": [
                {
                    "unit_id": 1,
                    "speech_xml": '<segment id="1" boundary_after="dialogue_turn"><dialogue><speaker ref="c-new">Hello.</speaker></dialogue></segment>',
                },
                {"unit_id": 2, "speech_xml": '<segment id="2">Goodbye.</segment>'},
            ],
        },
    }
    key = str(uuid.uuid4())
    url = f"speech-optimization-dispatch-batches/{claim['batch_id']}/submit"
    submitted = post(url, body, key)
    assert submitted.status_code in {200, 202}, submitted.get_json()
    repeated = post(url, body, key)
    assert repeated.status_code == submitted.status_code
    result = submitted.get_json()
    with database.session() as session:
        controls = get_generation_controls(session, case["session_id"])
        assert controls["revision"] == 1 and len(controls["characters"]) == 1
        assert controls["characters"][0]["status"] == "proposed"
        saved = session.get(m.Artifact, result["result_artifact_id"])
        assert saved.metadata_json["speech_markup"]["1"] == body["result"]["items"][0]["speech_xml"]
        assert not list(
            session.scalars(select(m.Job).where(m.Job.session_id == case["session_id"]))
        )
    status_url = f"/api/v1/sessions/{case['session_id']}/generation-plan/status"
    status = case["client"].get(status_url).get_json()
    assert status["current_input"]["artifact_id"] == result["result_artifact_id"]
    response = post(
        f"sessions/{case['session_id']}/generation-plan/prepare",
        {
            "source_artifact_id": result["result_artifact_id"],
            "expected_revision": status["session_revision"],
            "expected_plan_revision_id": status["selected_revision_id"],
        },
    )
    assert response.status_code == 200, response.get_json()
    revision = response.get_json()["selected_revision_id"]
    with database.session() as session:
        first = session.scalar(
            select(m.GenerationSegment)
            .where(m.GenerationSegment.plan_revision_id == revision)
            .order_by(m.GenerationSegment.ordinal)
        )
        assert first.optimized_text == "Hello."
        assert "c-new" in first.speech_plan_json["speech_xml"]
        assert first.paragraph_break_after is False
        save_generation_controls(
            session,
            case["session_id"],
            expected_revision=1,
            cast={"narrator": {"voice": "Kore"}, "characters": {"c-new": {"voice": "Puck"}}},
        )
    started = case["services"]["generation"].start(
        case["session_id"],
        speech_plan_revision_id=revision,
        run_override=overrides(performance_enabled=False),
    )
    requests = []

    def synthesize(text, settings, **kwargs):
        requests.append((text, settings["voice"]))
        return AudioSegment.silent(duration=20)

    handlers = case["services"]["workflow_handlers"]
    with patch.object(handlers.tts_providers, "synthesize", side_effect=synthesize):
        handlers.run_generation(
            {"generation_run_id": started["id"]}, lambda *_: None, threading.Event()
        )
    assert requests == [("Hello.", "Puck"), ("Goodbye.", "Kore")]


@pytest.mark.parametrize("outcome_enabled", [None, False, True])
def test_annotation_input_selection_agrees_across_planners(case, outcome_enabled):
    import json

    services = case["services"]
    sid = case["session_id"]
    sources = {}
    for role in ("prepared_text", "tts_optimized"):
        path = services["paths"].uploads / f"{role}.json"
        path.write_text(json.dumps([{"original_sentence": "Hello."}]))
        sources[role] = services["artifacts"].register(path, kind="json", role=role, session_id=sid)
    services["workspace_settings"].update(sid, "text", 0, {"llm_tts_document_optimization": True})
    if outcome_enabled is not None:
        with services["database"].session() as session:
            session.add(
                m.OutcomePlan(
                    session_id=sid,
                    value_json={
                        "transformations": {"llm_tts_document_optimization": outcome_enabled}
                    },
                )
            )
    expected = sources["prepared_text" if outcome_enabled is False else "tts_optimized"].id
    status = case["client"].get(f"/api/v1/sessions/{sid}/generation-plan/status").get_json()
    assert status["current_input"]["artifact_id"] == expected
    assert services["workflows"].resolve_stage(sid, "generate_audio").source_artifact_id == expected


def test_timed_annotated_cues_remain_integral_and_store_document_markup(case):
    from pathlib import Path

    database = case["services"]["database"]
    handlers = case["services"]["workflow_handlers"]
    with database.session() as session:
        record = session.get(m.SessionRecord, case["session_id"])
        record.workflow_kind = "voiceover"
        storage_key = record.storage_key
    directory = case["services"]["paths"].sessions / storage_key
    Path(directory).mkdir(parents=True, exist_ok=True)
    path = directory / "timed-dialogue.srt"
    text = "He paused. “Please come in.” The door opened slowly."
    path.write_text(
        f"1\n00:00:01,250 --> 00:00:06,750\n{text}\n\n2\n00:00:08,000 --> 00:00:09,000\nSilence.\n",
        encoding="utf-8",
    )
    xml = '<segment id="1">He paused. <dialogue>“Please come in.”</dialogue> The door opened slowly.</segment>'
    artifact = case["services"]["artifacts"].register(
        path,
        kind="srt",
        role="tts_optimized",
        session_id=case["session_id"],
        metadata={"speech_markup": {"1": xml}},
    )
    _doc, revision = handlers._store_srt_document(
        case["session_id"], artifact, "tts_optimization", language="en"
    )
    with database.session() as session:
        cues = list(
            session.scalars(
                select(m.Segment)
                .where(m.Segment.revision_id == revision)
                .order_by(m.Segment.ordinal)
            )
        )
        assert cues[0].metadata_json["speech_xml"] == xml
    records, _, _ = handlers._subtitle_generation_records(
        artifact, path, {"speech_block_max_chars": 25}, "en", case["session_id"]
    )
    assert len(records) == 2
    timing = records[0]["provenance"]["source_cues"][0]
    assert timing["start_ms"] == 1250 and timing["end_ms"] == 6750
    assert records[0]["alignment_group"] != records[1]["alignment_group"]
    plan, ids = handlers._store_generation_plan(case["session_id"], records, settings={})
    with database.session() as session:
        first = plan_blocks.block_by_id(session, ids[0])
        assert first.text == text
        assert first.source_segment_ids_json == [1]
        assert "<dialogue>" in first.speech_plan_json["speech_xml"]


def test_labels_left_in_the_text_by_an_older_import_are_speakers(case, tmp_path):
    handlers = case["services"]["workflow_handlers"]
    path = tmp_path / "older-import.srt"
    path.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nAnna: Good morning.\n\n"
        "2\n00:00:04,000 --> 00:00:05,000\nBen: Morning.\n\n"
        "3\n00:00:07,000 --> 00:00:08,000\nAnna: Chapter One: The Beginning.\n\n"
        "4\n00:00:10,000 --> 00:00:11,000\nBen: Remember: the door stays shut.\n",
        encoding="utf-8",
    )

    def spoken(name, metadata):
        artifact = case["services"]["artifacts"].register(
            shutil.copyfile(path, tmp_path / name),
            kind="srt",
            role="transcription",
            session_id=case["session_id"],
            metadata=metadata,
        )
        records, _, _ = handlers._subtitle_generation_records(
            artifact, path, {}, "en", case["session_id"]
        )
        return [(record.get("speaker") or None, record["text"]) for record in records]

    assert spoken("0.21.0.srt", {"imported_source_hash": "a" * 64}) == [
        ("Anna", "Good morning."),
        ("Ben", "Morning."),
        ("Anna", "Chapter One: The Beginning."),
        ("Ben", "Remember: the door stays shut."),
    ]
    # A label that a newer import left in the text is meant to be read.
    assert spoken("0.21.1.srt", {"imported_source_hash": "a" * 64, "saved_review": True})[0] == (
        None,
        "Anna: Good morning.",
    )


def test_configured_annotation_only_skips_word_rewriting_and_retains_srt_markup(case):
    import json

    from pandrator.logic.llm_handler import ChatCompletionResult

    handlers = case["services"]["workflow_handlers"]
    with case["services"]["database"].session() as session:
        storage_key = session.get(m.SessionRecord, case["session_id"]).storage_key
    path = case["services"]["paths"].sessions / storage_key / "configured-dialogue.srt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("1\n00:00:00,000 --> 00:00:03,000\nCome in.\n", encoding="utf-8")
    artifact = case["services"]["artifacts"].register(
        path, kind="srt", role="transcription", session_id=case["session_id"]
    )
    settings = {
        "llm_tts_annotation_mode": "dialogue",
        "llm_tts_annotation_only": True,
        "llm_provider_configs": [],
        "llm_default_model": "provider/model",
        "tts_optimization_model": "provider/model",
        "request_timeout_seconds": 30,
    }
    xml = '<segment id="1"><dialogue>Come in.</dialogue></segment>'
    with (
        patch.object(handlers, "_with_database_llm_settings", return_value=settings),
        patch(
            "pandrator.web.providers.tts_optimization.optimize_texts",
            side_effect=AssertionError("No rewriting during annotation-only"),
        ),
        patch(
            "pandrator.web.plans.speech_structure_analysis.chat_completion_with_metadata",
            return_value=ChatCompletionResult(
                content=json.dumps({"items": [{"unit_id": 1, "speech_xml": xml}]})
            ),
        ),
    ):
        result = handlers.optimize_tts(
            {
                "session_id": case["session_id"],
                "source_artifact_id": artifact.id,
                "settings": settings,
            },
            lambda *args: None,
            threading.Event(),
        )
    output, output_path = case["services"]["artifacts"].resolve(result["artifact_id"])
    assert output.metadata_json["speech_markup"]["1"] == xml
    assert "Come in." in output_path.read_text() and "<dialogue>" not in output_path.read_text()
    with case["services"]["database"].session() as session:
        cue = session.scalar(
            select(m.Segment).where(m.Segment.revision_id == output.metadata_json["revision_id"])
        )
        assert cue.metadata_json["speech_xml"] == xml


# The remap and its memo -----------------------------------------------------


def _remap_twice(xml: str, segment_id: str, text: str, characters: list[dict]) -> str:
    """Keep the two-parse ``remap_markup`` of 7d192acf as the parity oracle."""
    # Validate before ElementTree touches the input (DTD/entity guards and bounds).
    import re

    match = re.search(r'<segment\s[^>]*\bid\s*=\s*["\']([^"\']+)', xml)
    if not match:
        raise ValueError("Speech XML must have a segment ID.")
    parsed = parse_speech_markup(
        xml,
        expected_segment_id=match.group(1),
        expected_text=text,
        characters=characters,
    )
    root = ET.fromstring(parsed.xml)
    root.set("id", segment_id)
    return parse_speech_markup(
        ET.tostring(root, encoding="unicode"),
        expected_segment_id=segment_id,
        expected_text=text,
        characters=characters,
    ).xml


def test_remap_markup_matches_the_two_parse_round_trip():
    from pandrator.web.cast.generation_cast_runtime import remap_markup
    from tests.test_speech_markup import (
        REMAP_CHARACTERS,
        REMAP_DOCUMENTS,
        REMAP_REFUSED_DOCUMENTS,
    )

    for label, xml, text in REMAP_DOCUMENTS:
        for target in ("a", "b"):
            assert remap_markup(xml, target, text, REMAP_CHARACTERS) == _remap_twice(
                xml, target, text, REMAP_CHARACTERS
            ), (label, target)
    for _label, xml, text in REMAP_REFUSED_DOCUMENTS:
        for target in ("a", "b"):
            with pytest.raises(ValueError):
                _remap_twice(xml, target, text, REMAP_CHARACTERS)
            with pytest.raises(ValueError):
                remap_markup(xml, target, text, REMAP_CHARACTERS)


def test_a_carriage_return_now_remaps_where_the_round_trip_lost_it():
    from pandrator.web.cast.generation_cast_runtime import remap_markup

    xml = '<segment id="a">one&#13;two</segment>'
    text = "one\rtwo"
    assert remap_markup(xml, "b", text, []) == '<segment id="b">one&#13;two</segment>'
    with pytest.raises(ValueError):
        _remap_twice(xml, "b", text, [])


def test_the_remap_memo_reuses_a_parse_for_the_same_inputs(monkeypatch):
    from pandrator.web.cast import generation_cast_runtime, generation_rendering
    from pandrator.web.cast.generation_cast_runtime import remapped_markup
    from tests.test_speech_markup import REMAP_CHARACTERS

    parses: list[str] = []
    for module in (generation_cast_runtime, generation_rendering):
        real_parse = module.parse_speech_markup

        def parse(*args, _real=real_parse, **kwargs):
            parses.append(kwargs["expected_segment_id"])
            return _real(*args, **kwargs)

        monkeypatch.setattr(module, "parse_speech_markup", parse)

    text = "Plain text."
    xml = '<segment id="a">Plain text.</segment>'
    memo: dict = {}
    first = remapped_markup(xml, "a", text, REMAP_CHARACTERS, _parsed_markup=memo)
    assert parses == ["a"]
    # The canonical XML under this block's own ID is what was remembered.
    assert remapped_markup(xml, "a", text, REMAP_CHARACTERS, _parsed_markup=memo) is first
    assert parses == ["a"]
    # A remap to another ID stores its own canonical XML, which then hits.
    other = remapped_markup(xml, "b", text, REMAP_CHARACTERS, _parsed_markup=memo)
    assert parses == ["a", "a"]
    assert remapped_markup(other.xml, "b", text, REMAP_CHARACTERS, _parsed_markup=memo) is other
    assert parses == ["a", "a"]
    # An equal but not identical characters list hits.
    assert (
        remapped_markup(other.xml, "b", text, deepcopy(REMAP_CHARACTERS), _parsed_markup=memo)
        is other
    )
    assert parses == ["a", "a"]
    # A different list parses for itself and leaves the first entry in place.
    changed = deepcopy(REMAP_CHARACTERS)
    changed[0]["display_name"] = "Someone Else"
    own = remapped_markup(other.xml, "b", text, changed, _parsed_markup=memo)
    assert own is not other
    assert parses == ["a", "a", "b"]
    assert memo[(other.xml, "b", text)] == (REMAP_CHARACTERS, other)
    # A failed parse is never remembered, and raises again.
    for _attempt in range(2):
        with pytest.raises(ValueError, match="does not match expected_text"):
            remapped_markup(
                other.xml,
                "b",
                "Different text.",
                REMAP_CHARACTERS,
                _parsed_markup=memo,
            )
    assert parses == ["a", "a", "b", "b", "b"]
    # A render planning that receives the canonical XML finds the same record.
    from pandrator.web.cast.generation_rendering import build_render_parts

    build_render_parts(
        text,
        {"casting_enabled": False, "performance_enabled": False},
        speech_xml=other.xml,
        segment_id="b",
        controls={"characters": REMAP_CHARACTERS, "cast": {}},
        _read_only_controls=True,
        _parsed_markup=memo,
    )
    assert parses == ["a", "a", "b", "b", "b"]


def test_a_stored_scope_says_a_block_was_not_frozen_rather_than_changed(case):
    """A block a run's scope leaves out is absent from its snapshot, not changed."""
    from pandrator.web.cast.generation_cast_runtime import segment_render_parts
    from pandrator.web.db.frozen_scope import OUTSIDE_FROZEN_SCOPE
    from pandrator.web.plans.generation_performance_snapshot import performance_runtime_settings
    from pandrator.web.plans.performance_plans import (
        performance_for_segment,
        speech_markup_for_segment,
    )
    from tests.web_test_support import narrow_stored_run

    seed_cast(case)
    started = case["services"]["generation"].start(
        case["session_id"],
        speech_plan_revision_id=case["revision_id"],
        run_override=overrides(),
    )
    database = case["services"]["database"]
    first, kept, third = case["segment_ids"]

    def stored() -> dict:
        with database.snapshot_session() as session:
            return deepcopy(session.get_one(m.GenerationRun, started["id"]).settings_snapshot_json)

    def text_of(identifier: str) -> str:
        with database.snapshot_session() as session:
            segment = plan_blocks.block_by_id(session, identifier)
            return segment.optimized_text or segment.text

    whole = stored()
    assert "scope" not in whole["generation_control_snapshot"]
    assert "scope" not in whole["performance_snapshot"]
    original = narrow_stored_run(database, started["id"], [first])
    try:
        cut = stored()
        assert cut["generation_control_snapshot"]["scope"] == [first]
        assert cut["performance_snapshot"]["scope"] == [first]
        assert set(cut["generation_control_snapshot"]["segments"]) == {first}
        assert set(cut["performance_snapshot"]["annotations"]) == {first}
        settings = performance_runtime_settings(cut)
        with pytest.raises(ValueError, match=OUTSIDE_FROZEN_SCOPE):
            segment_render_parts(settings, cut, kept, text_of(kept))
        assert segment_render_parts(settings, cut, first, text_of(first)) == (
            segment_render_parts(performance_runtime_settings(whole), whole, first, text_of(first))
        )
        with pytest.raises(ValueError, match=OUTSIDE_FROZEN_SCOPE):
            performance_for_segment(cut, kept, text_of(kept))
        with pytest.raises(ValueError, match=OUTSIDE_FROZEN_SCOPE):
            speech_markup_for_segment(cut, kept, text_of(kept))
        assert performance_for_segment(cut, first, text_of(first)) == performance_for_segment(
            whole, first, text_of(first)
        )
        assert speech_markup_for_segment(cut, first, text_of(first)) == speech_markup_for_segment(
            whole, first, text_of(first)
        )
    finally:
        with database.immediate_session() as session:
            session.get_one(m.GenerationRun, started["id"]).settings_snapshot_json = original

    # An unscoped snapshot with an entry gone still reports a changed text.
    unscoped = deepcopy(original)
    del unscoped["generation_control_snapshot"]["segments"][kept]
    with pytest.raises(ValueError, match="Spoken text changed after the cast was frozen"):
        segment_render_parts(performance_runtime_settings(unscoped), unscoped, kept, text_of(kept))
    unannotated = deepcopy(original)
    del unannotated["performance_snapshot"]["annotations"][kept]
    with pytest.raises(ValueError, match="absent from the adopted performance snapshot"):
        performance_for_segment(unannotated, kept, text_of(kept))
    with pytest.raises(ValueError, match="absent from the adopted performance snapshot"):
        speech_markup_for_segment(unannotated, kept, text_of(kept))
