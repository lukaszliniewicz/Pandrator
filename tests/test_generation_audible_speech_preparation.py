"""Actual audible run choices are captured without changing editable selections."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from pandrator.web.cast import plan_blocks
from pandrator.web.cast.generation_cast_runtime import segment_render_parts
from pandrator.web.cast.generation_controls import get_generation_controls, save_generation_controls
from pandrator.web.cast.speech_input_contracts import (
    BASE_VOICE_SETTING_KEYS,
    PROJECT_SPEECH_BINDING_KEY,
    PROJECT_SPEECH_INPUT_KEY,
    PROJECT_SPEECH_SELECTOR_KEY,
    PROJECT_SPEECH_SOURCE_KEY,
)
from pandrator.web.db import models as m
from pandrator.web.generation import generation_speech_preparation as preparation
from pandrator.web.jobs.jobs import Worker
from pandrator.web.plans.generation_audio_identity import (
    identity_for_storage,
    plan_audio_identities,
)
from pandrator.web.plans.generation_performance_snapshot import performance_runtime_settings
from tests.test_evidence_access_routes import body, headers
from tests.test_generation_run_speech_preparation import run_project as run_project  # noqa: F401
from tests.test_generation_run_speech_preparation import stages, state
from tests.test_project_tts_retention import case as case  # noqa: F401
from tests.test_project_tts_retention import design as design  # noqa: F401
from tests.test_project_tts_retention import input_paths
from tests.test_project_tts_retention import no_network as no_network  # noqa: F401
from tests.test_project_tts_retention import project as project  # noqa: F401
from tests.test_project_tts_retention import retained as retained  # noqa: F401
from tests.test_provider_workspace_access import scoped_token
from tests.test_retained_preview_workspace import MODEL, transport


def defaults(p, **overrides):
    settings = p.r.f.services.workspace_settings
    current = settings.get(p.source["id"], "tts")
    return settings.update(
        p.source["id"], "tts", current["revision"], {**current["override"], **overrides}
    )


def segment_ids(g):
    with g.p.r.f.case.database.snapshot_session() as session:
        return list(
            session.scalars(
                select(m.GenerationSegment.id)
                .where(
                    m.GenerationSegment.plan_revision_id == g.revision,
                )
                .order_by(m.GenerationSegment.ordinal)
            )
        )


def physical(g, choice):
    with g.p.r.f.case.database.immediate_session() as session:
        segment = plan_blocks.block_by_id(session, segment_ids(g)[0])
        segment.voice_id, segment.voice = choice.get("voice_id"), choice.get("voice")


def freeze(g, **kwargs):
    return g.service.prepare_start(g.p.source["id"], **kwargs)


def publish(g, prepared):
    from pandrator.web.accounts.execution_actor import execution_actor_scope
    from tests.test_voice_sample_execution_access import api_actor

    p = g.p
    actor, _token = api_actor(p.r.f.case, p.r.f.users.alice_id, p.r.f.users.workspace_id)
    try:
        with execution_actor_scope(actor), p.r.f.case.database.immediate_session() as session:
            return g.service.start_in_session(session, p.source["id"], prepared=prepared)
    finally:
        g.service.cleanup_prepared_start(prepared)


def parts(prepared, identifier, text="A run-owned narration sentence."):
    snapshot = prepared["frozen_snapshot"]
    return segment_render_parts(performance_runtime_settings(snapshot), snapshot, identifier, text)


@pytest.mark.parametrize("managed", [False, True])
def test_initial_physical_choice_is_retained_without_saved_row(run_project, managed):
    g, p = run_project, run_project.p
    defaults(p, voice_mode_version=0)
    physical(g, {"voice_id": p.r.voice["id"]} if managed else {"voice": "workshop-reference"})
    before = state(p)
    prepared = freeze(g)
    selected = parts(prepared, segment_ids(g)[0])[0]["settings"]
    assert selected[PROJECT_SPEECH_INPUT_KEY] is not None
    assert selected[PROJECT_SPEECH_SOURCE_KEY]["version"] == 2
    assert PROJECT_SPEECH_INPUT_KEY not in prepared["frozen_snapshot"]["tts"]
    publish(g, prepared)
    assert state(p) == before and len(input_paths(p)) == 2
    with p.r.f.case.database.snapshot_session() as session:
        assert (
            plan_audio_identities(session, g.revision, prepared["frozen_snapshot"])
            == prepared["frozen_snapshot"]["generation_audio_identities"]
        )


@pytest.mark.parametrize("managed", [False, True])
def test_selected_identity_overrides_saved_segment_without_inheriting_pin(run_project, managed):
    from pandrator.web.cast.project_speech_references import put_project_speech_reference
    from tests.test_retained_preview_workspace import MODEL

    g, p = run_project, run_project.p
    defaults(p, voice_mode_version=0)
    identifier = segment_ids(g)[0]
    with p.r.f.case.database.immediate_session() as session:
        put_project_speech_reference(
            session,
            p.source["id"],
            f"segment:{identifier}",
            selector={"voice": "old-choice"},
            binding={
                "adapter": "audio_cpp",
                "model": MODEL,
                "voice": "old-choice",
                "display_name": "Old",
            },
            pin=None,
            expected_revision=0,
            authorization_guard=lambda _s: None,
        )
    override = {"voice_id": p.r.voice["id"]} if managed else {"voice": "workshop-reference"}
    prepared = freeze(g, selected_segment_override={"tts": override}, segment_ids=[identifier])
    selected = parts(prepared, identifier)[0]["settings"]
    assert (
        selected["voice"] == "workshop-reference" and selected[PROJECT_SPEECH_INPUT_KEY] is not None
    )
    assert prepared["frozen_snapshot"]["generation_control_snapshot"]["segments"][identifier][
        "voice_binding"
    ].get("voice_id") == override.get("voice_id")
    publish(g, prepared)


def test_strict_single_ignores_alternate_identity(run_project):
    g = run_project
    prepared = freeze(
        g,
        selected_segment_override={"tts": {"voice_id": "missing-managed", "voice": "other"}},
        segment_ids=segment_ids(g),
    )
    assert prepared["frozen_snapshot"]["tts"]["voice"] == "workshop-reference"
    assert not (prepared["frozen_snapshot"].get("generation_control_snapshot") or {}).get(
        "resolved_bindings"
    )
    publish(g, prepared)


def second_reference(p):
    from tests.test_voice_crud_workspace_access import create, sample

    r = p.r
    voice = body(
        create(r.f.users.alice, r.f.users.ah, "Second audible voice", wid=r.f.users.workspace_id),
        201,
    )
    sid, _aid, _path = sample(r.f.case, voice)
    with r.f.case.database.immediate_session() as session:
        session.get_one(m.Voice, voice["id"]).metadata_json = {
            "providers": {
                "audio_cpp": {
                    "status": "ready",
                    "resource_kind": "linked_reference",
                    "voice_id": "second-reference",
                }
            }
        }
        row = session.get_one(m.VoiceSample, sid)
        row.transcript, row.transcript_reviewed = "Second retained transcript.", True
    return voice


def cast_setup(g, *, fallback=False, two_sources=False):
    p = g.p
    defaults(p, casting_enabled=True, performance_enabled=False)
    cast = {
        "characters": {"a": {"voice_id": p.r.voice["id"]}, "b": {"voice": "workshop-reference"}}
    }
    if two_sources:
        second = second_reference(p)
        cast["characters"]["b"] = {"voice_id": second["id"]}
    with p.r.f.case.database.immediate_session() as session:
        save_generation_controls(
            session,
            p.source["id"],
            expected_revision=0,
            characters=[{"id": "a", "display_name": "A"}, {"id": "b", "display_name": "B"}],
            cast=cast,
        )
        identifier = segment_ids(g)[0]
        segment = plan_blocks.block_by_id(session, identifier)
        segment.text = "Alpha speaks. Beta replies." + (" Narrator closes." if fallback else "")
        segment.speech_plan_json = {
            "speech_xml": f'<segment id="{identifier}">'
            '<dialogue><speaker ref="a">Alpha speaks.</speaker></dialogue> '
            '<dialogue><speaker ref="b">Beta replies.</speaker></dialogue>'
            + (" Narrator closes." if fallback else "")
            + "</segment>"
        }
    return identifier


def test_same_material_across_cast_slots_deduplicates_and_fallback_is_local(run_project):
    g, p = run_project, run_project.p
    identifier = cast_setup(g, fallback=True)
    prepared = freeze(g)
    carrier = prepared["_speech_preparation"]
    assert len(carrier._materials) == 1
    snapshot = prepared["frozen_snapshot"]
    entry = snapshot["generation_control_snapshot"]["segments"][identifier]
    assert entry["controls"]["_base_voice_settings"][PROJECT_SPEECH_INPUT_KEY] is not None
    assert PROJECT_SPEECH_INPUT_KEY not in snapshot["tts"]
    result = publish(g, prepared)
    assert len(input_paths(p)) == 2
    with p.r.f.case.database.snapshot_session() as session:
        run = session.get_one(m.GenerationRun, result["id"])
        assert (
            plan_audio_identities(session, g.revision, run.settings_snapshot_json)
            == snapshot["generation_audio_identities"]
        )


def test_narrator_fallback_of_one_segment_never_leaks_into_cast_only_sibling(
    run_project, monkeypatch
):
    from pandrator.web.cast import generation_rendering

    g, p = run_project, run_project.p
    cast_setup(g)
    plan = g.service.create_plan(
        p.source["id"],
        source_revision_id=None,
        settings={},
        segments=[
            {"text": "Alpha speaks. Beta replies. Narrator closes.", "language": "en"},
            {"text": "Alpha speaks. Beta replies.", "language": "en"},
        ],
    )
    g.revision = plan["active_revision_id"]
    first, second = segment_ids(g)

    def write(first_narrator):
        with p.r.f.case.database.immediate_session() as session:
            for identifier, narrator in ((first, first_narrator), (second, False)):
                segment = plan_blocks.block_by_id(session, identifier)
                segment.text = "Alpha speaks. Beta replies." + (
                    " Narrator closes." if narrator else ""
                )
                segment.speech_plan_json = {
                    "speech_xml": f'<segment id="{identifier}">'
                    '<dialogue><speaker ref="a">Alpha speaks.</speaker></dialogue> '
                    '<dialogue><speaker ref="b">Beta replies.</speaker></dialogue>'
                    + (" Narrator closes." if narrator else "")
                    + "</segment>"
                }

    write(False)
    prepared = freeze(g)
    expected = prepared["frozen_snapshot"]["generation_audio_identities"][second]
    g.service.cleanup_prepared_start(prepared)

    write(True)
    # Controls each segment is rendered with, as the freeze loop hands them over.
    seen = {}
    original = generation_rendering.build_render_parts

    def spy(*args, **kwargs):
        seen.setdefault(
            kwargs.get("segment_id"), "_base_voice_settings" in (kwargs.get("controls") or {})
        )
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(generation_rendering, "build_render_parts", spy)
        prepared = freeze(g)
    snapshot = prepared["frozen_snapshot"]
    entries = snapshot["generation_control_snapshot"]["segments"]
    assert entries[first]["controls"]["_base_voice_settings"][PROJECT_SPEECH_INPUT_KEY] is not None
    assert "controls" not in entries[second]
    assert snapshot["generation_audio_identities"][second] == expected
    # Segments share one controls copy shallowly; the cast-only sibling must not be
    # handed the first segment's narrator fallback.
    assert seen[second] is False
    publish(g, prepared)


def test_all_cast_never_captures_or_reads_unused_narrator(run_project, monkeypatch):
    g = run_project
    cast_setup(g)
    defaults(
        g.p, casting_enabled=True, voice_id="missing-unused-narrator", voice="missing-unused-alias"
    )
    original = preparation.capture_speech_selection
    calls = []

    def capture(session, paths, owner, selector, settings):
        assert selector.get("voice_id") != "missing-unused-narrator"
        assert settings.get("voice") != "missing-unused-alias"
        calls.append(selector)
        return original(session, paths, owner, selector, settings)

    monkeypatch.setattr(preparation, "capture_speech_selection", capture)
    monkeypatch.setattr(
        "pandrator.web.voices.voice_library.resolve_audio_cpp_voice_reference",
        lambda *_a, **_k: pytest.fail("unused narrator source read"),
    )
    prepared = freeze(g)
    assert calls and PROJECT_SPEECH_INPUT_KEY not in prepared["frozen_snapshot"]["tts"]
    publish(g, prepared)


def narration_plan(g, languages):
    """A cast book whose every block is narration, in the given languages."""
    p = g.p
    defaults(p, casting_enabled=True, performance_enabled=False)
    plan = g.service.create_plan(
        p.source["id"],
        source_revision_id=None,
        settings={},
        segments=[
            {"text": f"Narrated block {index}.", "language": language}
            for index, language in enumerate(languages, start=1)
        ],
    )
    g.revision = plan["active_revision_id"]
    return segment_ids(g)


def narration_entry(snapshot, identifier):
    return snapshot["generation_control_snapshot"]["segments"][identifier]["controls"][
        "_base_voice_settings"
    ]


def direct_binding(p, base, *, capture, carrier):
    """Bind one block's own base settings as the freeze would, without the cache."""
    from pandrator.web.cast.project_tts_settings import bind_project_tts_reference

    local = {"tts": deepcopy(base)}
    with p.r.f.case.database.snapshot_session() as session:
        bind_project_tts_reference(
            session,
            p.source["id"],
            local,
            _missing_selection=(carrier.missing_audible_selection if capture else None),
            _resolve_missing_managed=not capture,
        )
    return {key: local["tts"].get(key) for key in BASE_VOICE_SETTING_KEYS}


def test_narrator_reference_is_bound_once_per_distinct_input(run_project, monkeypatch):
    from pandrator.web.cast import project_tts_settings as binder

    g = run_project
    identifiers = narration_plan(g, ["en"] * 6)
    rendered = identifiers[:2]
    original = binder.bind_project_tts_reference
    captured = []

    def counting(session, session_id, snapshot, **kwargs):
        captured.append(kwargs.get("_missing_selection") is not None)
        return original(session, session_id, snapshot, **kwargs)

    monkeypatch.setattr(binder, "bind_project_tts_reference", counting)
    prepared = freeze(g, segment_ids=rendered)
    try:
        # A start of some blocks freezes the cast for the blocks it renders
        # only, so the four it keeps are never bound.
        assert captured == [True]
    finally:
        g.service.cleanup_prepared_start(prepared)
    captured.clear()
    # With a voice-change pause every block is frozen, and the kept ones bind
    # too: once without capture, beside the rendered blocks' one with it.
    prepared = freeze(
        g,
        segment_ids=rendered,
        run_override={"audio": {"voice_change_silence_ms": 300}},
    )
    try:
        assert len(captured) <= 2, captured
        assert sorted(captured) == [False, True]
    finally:
        g.service.cleanup_prepared_start(prepared)


@pytest.mark.parametrize(
    "languages",
    [
        pytest.param(["en"] * 6, id="one-language"),
        pytest.param(["en"] * 3 + ["de"] * 3, id="two-languages"),
    ],
)
def test_narrator_entries_equal_a_direct_binding(run_project, languages):
    g, p = run_project, run_project.p
    identifiers = narration_plan(g, languages)
    rendered = [identifiers[0], identifiers[3]]

    def compared(prepared, entries, rendered_only=False):
        try:
            snapshot = prepared["frozen_snapshot"]
            cast = snapshot["generation_control_snapshot"]
            if rendered_only:
                assert set(cast["segments"]) == set(rendered)
                assert cast["scope"] == sorted(rendered)
            carrier = prepared["_speech_preparation"]
            base_settings = performance_runtime_settings(snapshot)
            with p.r.f.case.database.snapshot_session() as session:
                for identifier in entries:
                    segment = plan_blocks.block_by_id(session, identifier)
                    base = dict(base_settings)
                    if segment.voice:
                        base["voice"] = base["speaker"] = segment.voice
                    if segment.language:
                        base["language"] = segment.language
                    expected = direct_binding(
                        p, base, capture=identifier in rendered, carrier=carrier
                    )
                    assert narration_entry(snapshot, identifier) == expected, identifier
        finally:
            g.service.cleanup_prepared_start(prepared)

    # A start of some blocks stores the cast entries of the blocks it renders.
    compared(freeze(g, segment_ids=rendered), rendered, rendered_only=True)
    # With a voice-change pause every block is frozen, kept ones included.
    compared(
        freeze(
            g,
            segment_ids=rendered,
            run_override={"audio": {"voice_change_silence_ms": 300}},
        ),
        identifiers,
    )


def test_narrator_entries_bound_from_one_input_share_no_object(run_project):
    g, p = run_project, run_project.p
    identifiers = narration_plan(g, ["en"] * 3)
    prepared = freeze(g, segment_ids=identifiers)
    try:
        snapshot = prepared["frozen_snapshot"]
        carrier = prepared["_speech_preparation"]
        first, second, third = (narration_entry(snapshot, identifier) for identifier in identifiers)
        assert first == second == third
        assert first[PROJECT_SPEECH_INPUT_KEY] is not None
        # Two entries bound later from the same input keep their own values.
        first[PROJECT_SPEECH_INPUT_KEY]["content_hash"] = "0" * 64
        first[PROJECT_SPEECH_BINDING_KEY]["display_name"] = "Changed"
        first["voice"] = "changed"
        assert second[PROJECT_SPEECH_INPUT_KEY]["content_hash"] != "0" * 64
        assert second[PROJECT_SPEECH_BINDING_KEY]["display_name"] != "Changed"
        assert third == second
        # And a later binding from that input still gives the unchanged one.
        base = performance_runtime_settings(snapshot)
        base["language"] = "en"
        assert direct_binding(p, base, capture=True, carrier=carrier) == second
    finally:
        g.service.cleanup_prepared_start(prepared)


@pytest.mark.parametrize(
    "tamper",
    [
        "local",
        "fallback",
        "pending",
        "source",
        "service",
        "service_id",
        "preview_service_id",
        "preview_adapter",
        "alternate",
        "rollback",
    ],
)
def test_multi_selection_publication_rejects_tampering_and_cleans(run_project, monkeypatch, tamper):
    g, p = run_project, run_project.p
    identifier = cast_setup(g, fallback=True, two_sources=True)
    created = stages(monkeypatch)
    prepared = freeze(g)
    snapshot = prepared["frozen_snapshot"]
    if tamper == "local":
        entry = snapshot["generation_control_snapshot"]["segments"][identifier]
        entry["resolved_bindings"] = {}
    elif tamper == "fallback":
        snapshot["generation_control_snapshot"]["segments"][identifier]["controls"][
            "_base_voice_settings"
        ][PROJECT_SPEECH_INPUT_KEY] = None
    elif tamper == "pending":
        resolution = next(
            iter(snapshot["generation_control_snapshot"]["resolved_bindings"].values())
        )
        resolution[PROJECT_SPEECH_INPUT_KEY]["content_hash"] = "0" * 64
        with p.r.f.case.database.snapshot_session() as session:
            identity = plan_audio_identities(
                session,
                g.revision,
                snapshot,
                _pending_proof=prepared["_speech_preparation"].pending_proof,
            )
            assert any(value.get("performance_error") for value in identity.values())
    elif tamper in {"service", "service_id", "preview_service_id", "preview_adapter"}:
        snapshot["tts"][tamper] = "gemini"
    elif tamper == "alternate":
        snapshot["selected_segment_override"] = {"tts": {"voice_id": "new-choice"}}
    elif tamper == "source":
        with p.r.f.case.database.immediate_session() as session:
            session.get_one(m.VoiceSample, p.r.sid).transcript = "Changed after staging."
    try:
        with pytest.raises(RuntimeError if tamper == "rollback" else ValueError):
            with p.r.f.case.database.immediate_session() as session:
                g.service.start_in_session(session, p.source["id"], prepared=prepared)
                assert tamper == "rollback"
                raise RuntimeError("synthetic rollback")
    finally:
        g.service.cleanup_prepared_start(prepared)
    assert input_paths(p) == []
    assert created and all(not p.r.f.services.paths.managed_path(path).exists() for path in created)


def test_subset_skips_missing_unrequested_choice_and_stores_the_rendered_identity(run_project):
    g, p = run_project, run_project.p
    defaults(p, voice_mode_version=0)
    second = second_reference(p)
    with p.r.f.case.database.immediate_session() as session:
        for sample in session.scalars(
            select(m.VoiceSample).where(m.VoiceSample.voice_id == second["id"])
        ):
            session.delete(sample)
    plan = g.service.create_plan(
        p.source["id"],
        source_revision_id=None,
        settings={},
        segments=[
            {"text": "Requested segment.", "voice": "workshop-reference"},
            {"text": "Unrequested segment.", "voice_id": second["id"]},
        ],
    )
    g.revision = plan["active_revision_id"]
    ids = segment_ids(g)
    prepared = freeze(g, segment_ids=[ids[0]])
    assert len(prepared["_speech_preparation"]._materials) == 1
    # The cast map covers the blocks the start renders; the identities are the
    # rendered block's, because the job compares only those.
    assert set(prepared["frozen_snapshot"]["generation_audio_identities"]) == {ids[0]}
    cast = prepared["frozen_snapshot"]["generation_control_snapshot"]
    assert set(cast["segments"]) == {ids[0]}
    assert cast["scope"] == [ids[0]]
    publish(g, prepared)


@pytest.mark.parametrize("creator_removed", [False, True])
def test_project_only_fresh_denial_and_explicit_run_reuse_after_deletion(
    run_project, monkeypatch, creator_removed
):
    g, p = run_project, run_project.p
    defaults(p, voice_mode_version=0)
    physical(g, {"voice_id": p.r.voice["id"]})
    _token, bearer = scoped_token(
        p.r.f.case,
        p.r.f.users.alice_id,
        {"app.read", "app.write", "app.run"},
        project=p.source["project_id"],
    )
    path = f"/api/v1/sessions/{p.source['id']}/generation-runs"
    denied = p.r.f.users.alice.post(path, json={}, headers=headers(bearer, "fresh-audible-denied"))
    assert denied.status_code == 404
    first = publish(g, freeze(g))
    with p.r.f.case.database.immediate_session() as session:
        session.delete(session.get_one(m.VoiceSample, p.r.sid))
        session.delete(session.get_one(m.Voice, p.r.voice["id"]))
        if creator_removed:
            session.get_one(m.User, p.r.f.users.alice_id).is_active = False
            session.delete(
                session.get_one(
                    m.WorkspaceMembership, (p.r.f.users.workspace_id, p.r.f.users.alice_id)
                )
            )
    _peer_token, bearer = scoped_token(
        p.r.f.case,
        p.r.f.users.bob_id,
        {"app.read", "app.write", "app.run"},
        project=p.source["project_id"],
    )
    p.r.path.unlink()
    monkeypatch.setattr(
        preparation, "capture_speech_selection", lambda *_a, **_k: pytest.fail("carried reread")
    )
    result = body(
        p.r.f.users.bob.post(
            path,
            json={"settings_source": "run", "settings_source_run_id": first["id"]},
            headers=headers(bearer, "carried-audible-reuse"),
        ),
        202,
    )
    with p.r.f.case.database.snapshot_session() as session:
        one, two = (
            session.get_one(m.GenerationRun, first["id"]),
            session.get_one(m.GenerationRun, result["id"]),
        )
        one_cast = one.settings_snapshot_json["generation_control_snapshot"]
        two_cast = two.settings_snapshot_json["generation_control_snapshot"]
        assert two_cast["resolved_bindings"] == one_cast["resolved_bindings"]
        identifier = segment_ids(g)[0]
        assert (
            two_cast["segments"][identifier]["voice_binding"]
            == one_cast["segments"][identifier]["voice_binding"]
        )
        assert (
            two.settings_snapshot_json["generation_audio_identities"]
            == one.settings_snapshot_json["generation_audio_identities"]
        )


def test_registered_worker_uses_retained_physical_choice_and_frozen_identity(
    run_project, monkeypatch
):
    from pandrator.web.plans.generation_audio_identity import IDENTITY_KEY

    g, p = run_project, run_project.p
    defaults(p, voice_mode_version=0)
    physical(g, {"voice_id": p.r.voice["id"]})
    result = publish(g, freeze(g))
    with p.r.f.case.database.immediate_session() as session:
        session.delete(session.get_one(m.VoiceSample, p.r.sid))
        session.delete(session.get_one(m.Voice, p.r.voice["id"]))
    p.r.path.unlink()
    handlers = p.r.f.case.app.extensions["pandrator"]["workflow_handlers"]
    monkeypatch.setattr(
        handlers,
        "prepare_audio_cpp_voice_reference",
        lambda *_a, **_k: pytest.fail("legacy source reader"),
    )
    calls = transport(monkeypatch)
    worker = Worker(p.r.f.services.jobs, "audible-input-worker", handlers.handlers())
    assert worker.run_once()
    with p.r.f.case.database.snapshot_session() as session:
        job = session.scalar(select(m.Job).where(m.Job.kind == "generation.run"))
        assert job is not None and job.status == "succeeded", (
            job.error_message if job else "missing"
        )
        run = session.get_one(m.GenerationRun, result["id"])
        take = session.scalar(select(m.AudioTake).where(m.AudioTake.generation_run_id == run.id))
        assert take is not None
        artifact = session.get_one(m.Artifact, take.artifact_id)
        assert artifact.metadata_json[IDENTITY_KEY] == identity_for_storage(
            run.settings_snapshot_json["generation_audio_identities"][take.generation_segment_id]
        )
        assert "The selected original reference." in str(calls)
        assert session.scalar(select(func.count()).select_from(m.ProjectSpeechReference)) == 0


@pytest.mark.parametrize("failure", ["prepare_second", "publish_second", "role", "lease"])
def test_two_material_failure_is_atomic_and_cleans_every_owned_stage(
    run_project, monkeypatch, failure
):
    g, p = run_project, run_project.p
    cast_setup(g, two_sources=True)
    created = stages(monkeypatch)
    prepare_original, publish_original = (
        preparation.prepare_speech_input,
        preparation.publish_speech_input,
    )
    count = 0

    def prepare(*args, **kwargs):
        nonlocal count
        count += 1
        if count == 2 and failure == "prepare_second":
            raise ValueError("synthetic second preparation failure")
        result = prepare_original(*args, **kwargs)
        if count == 2 and failure == "role":
            with p.r.f.case.database.immediate_session() as session:
                session.delete(
                    session.get_one(
                        m.WorkspaceMembership, (p.r.f.users.workspace_id, p.r.f.users.alice_id)
                    )
                )
        return result

    monkeypatch.setattr(preparation, "prepare_speech_input", prepare)
    publications = 0

    def publish_material(*args, **kwargs):
        nonlocal publications
        publications += 1
        result = publish_original(*args, **kwargs)
        if publications == 2 and failure == "publish_second":
            raise ValueError("synthetic second publication failure")
        return result

    monkeypatch.setattr(preparation, "publish_speech_input", publish_material)
    if failure == "role":
        response = p.r.f.users.alice.post(
            f"/api/v1/sessions/{p.source['id']}/generation-runs",
            json={},
            headers=headers(p.r.f.users.ah, "second-input-role-loss"),
        )
        assert response.status_code == 404, response.get_json()
    else:
        lease_active = True

        def guard():
            if not lease_active:
                raise RuntimeError("synthetic multi-input lease loss")

        if failure == "prepare_second":
            with pytest.raises(ValueError, match="second preparation"):
                freeze(g, before_io=guard)
        else:
            prepared = freeze(g, before_io=guard)
            assert len(prepared["_speech_preparation"]._materials) == 2
            if failure == "lease":
                lease_active = False
                # The real admission callback is checked at each byte boundary.
                with pytest.raises(RuntimeError, match="lease loss"):
                    prepared["_speech_preparation"]._io()
                g.service.cleanup_prepared_start(prepared)
            else:
                with pytest.raises(ValueError, match="second publication"):
                    publish(g, prepared)
                assert publications == 2
    assert input_paths(p) == []
    assert created and all(not p.r.f.services.paths.managed_path(path).exists() for path in created)


def test_run_source_preserves_choices_while_current_source_uses_edits(run_project):
    g, p = run_project, run_project.p
    defaults(p, voice_mode_version=0)
    physical(g, {"voice_id": p.r.voice["id"]})
    first = publish(g, freeze(g))
    physical(g, {"voice": "new-null-choice"})
    prepared = freeze(g, settings_source="run", settings_source_run_id=first["id"])
    assert parts(prepared, segment_ids(g)[0])[0]["settings"]["voice"] == "workshop-reference"
    assert "_speech_preparation" not in prepared
    publish(g, prepared)
    current = freeze(g, settings_source="current")
    assert parts(current, segment_ids(g)[0])[0]["settings"]["voice"] == "new-null-choice"
    assert parts(current, segment_ids(g)[0])[0]["settings"][PROJECT_SPEECH_INPUT_KEY] is None
    publish(g, current)


@pytest.mark.parametrize("change", ["pin", "binding", "hash", "extra", "version"])
def test_v2_source_evidence_cannot_broaden_reuse(change):
    from uuid import uuid4

    from pandrator.web.cast.speech_input_contracts import (
        PROJECT_SPEECH_BINDING_KEY,
        PreparedSpeechSelection,
        SpeechInputError,
        canonical_json,
    )
    from pandrator.web.plans.generation_audio_identity import source_voice_reference_hash
    from tests.test_generation_run_speech_preparation import source_settings

    settings = source_settings()
    evidence = {
        "version": 2,
        "pin": deepcopy(settings[PROJECT_SPEECH_INPUT_KEY]),
        "binding": deepcopy(settings[PROJECT_SPEECH_BINDING_KEY]),
        "reference_identity": {
            "sample_id": str(uuid4()),
            "artifact_id": str(uuid4()),
            "content_hash": "a" * 64,
            "transcript_hash": "b" * 64,
        },
    }
    settings[PROJECT_SPEECH_SOURCE_KEY] = evidence
    assert source_voice_reference_hash(settings) is not None
    selection = PreparedSpeechSelection(
        "{}",
        canonical_json(settings[PROJECT_SPEECH_BINDING_KEY]),
        canonical_json(settings[PROJECT_SPEECH_INPUT_KEY]),
        canonical_json(evidence),
    )
    copied = selection.source
    assert copied is not None
    copied["reference_identity"]["sample_id"] = "changed-copy"
    unchanged = selection.source
    assert unchanged is not None
    assert unchanged["reference_identity"]["sample_id"] != "changed-copy"
    if change == "pin":
        evidence["pin"]["content_hash"] = "c" * 64
    elif change == "binding":
        evidence["binding"]["voice"] = "different"
    elif change == "hash":
        evidence["reference_identity"]["content_hash"] = "bad"
    elif change == "extra":
        evidence["reference_identity"]["path"] = "not-allowed"
    else:
        evidence["version"] = True
    assert source_voice_reference_hash(settings) is None
    malformed = PreparedSpeechSelection(
        selection.selector_json,
        selection.binding_json,
        selection.pin_json,
        canonical_json(evidence),
    )
    with pytest.raises(SpeechInputError, match="source identity"):
        _ = malformed.source


def test_partial_stale_generation_preserves_prior_take_and_stores_the_rendered_identity(
    run_project, monkeypatch
):
    g, p = run_project, run_project.p
    defaults(p, voice_mode_version=0)
    plan = g.service.create_plan(
        p.source["id"],
        source_revision_id=None,
        settings={},
        segments=[
            {"text": "First audible sentence.", "voice": "workshop-reference"},
            {"text": "Second audible sentence.", "voice": "workshop-reference"},
        ],
    )
    g.revision = plan["active_revision_id"]
    ids = segment_ids(g)
    first = publish(g, freeze(g))
    transport(monkeypatch)
    handlers = p.r.f.case.app.extensions["pandrator"]["workflow_handlers"]
    worker = Worker(p.r.f.services.jobs, "partial-audible-worker", handlers.handlers())
    assert worker.run_once()
    with p.r.f.case.database.immediate_session() as session:
        run = session.get_one(m.GenerationRun, first["id"])
        assert run.status == "completed", run.status
        plan_blocks.block_by_id(session, ids[0]).status = "pending"
        preserved = session.scalar(
            select(m.AudioTake).where(
                m.AudioTake.generation_segment_id == ids[1], m.AudioTake.is_active.is_(True)
            )
        )
        assert preserved is not None
        preserved_id = preserved.id
    prepared = freeze(g, stale_only=True)
    assert prepared["requested_segment_ids"] == [ids[0]]
    assert prepared["reusable_take_ids"] == {ids[1]: preserved_id}
    assert set(prepared["frozen_snapshot"]["generation_audio_identities"]) == {ids[0]}
    second = publish(g, prepared)
    assert worker.run_once()
    with p.r.f.case.database.snapshot_session() as session:
        run = session.get_one(m.GenerationRun, second["id"])
        assert run.status == "completed", run.status
        assert set(run.settings_snapshot_json["generation_audio_identities"]) == {ids[0]}
        # Only the rendered block has a take of the run; the kept block's take
        # is listed, not copied.
        takes = list(
            session.scalars(select(m.AudioTake).where(m.AudioTake.generation_run_id == run.id))
        )
        assert [ids[0]] == [take.generation_segment_id for take in takes]
        listed = list(
            session.execute(
                select(
                    m.generation_run_takes_table.c.block_id,
                    m.generation_run_takes_table.c.take_id,
                ).where(m.generation_run_takes_table.c.run_id == run.id)
            )
        )
        assert listed == [(ids[1], preserved_id)]


@pytest.mark.parametrize(
    "xml_body,text",
    [
        (
            '<dialogue><speaker ref="a">Alpha.</speaker></dialogue> '
            '<dialogue><speaker ref="b">Beta.</speaker></dialogue>',
            "Alpha. Beta.",
        ),
        ('... <dialogue><speaker ref="a">Alpha.</speaker></dialogue> ...', "... Alpha. ..."),
        (
            "<narrator>Start.</narrator> "
            '<dialogue><speaker ref="a">Alpha.</speaker></dialogue> ...',
            "Start. Alpha. ...",
        ),
    ],
)
def test_v2_separator_optimization_preserves_existing_primary_parts(xml_body, text):
    from uuid import uuid4

    from pandrator.logic.speech_performance import compile_performance, content_hash
    from pandrator.web.cast.generation_cast_runtime import (
        apply_resolved_binding,
        cast_resolution_key,
    )
    from pandrator.web.cast.generation_rendering import build_render_parts
    from pandrator.web.plans.generation_audio_identity import _material_settings
    from pandrator.web.settings.settings_policy import stable_hash as _hash

    identifier = str(uuid4())
    settings = {
        "service": "gemini",
        "model": "gemini-2.5-flash-tts",
        "voice": "Narrator",
        "casting_enabled": True,
        "performance_enabled": True,
        "_subtitle_timed": False,
        "in_segment_voice_change_silence_ms": 0,
    }
    controls = {
        "characters": [{"id": "a", "display_name": "A"}, {"id": "b", "display_name": "B"}],
        "cast": {"characters": {"a": {"voice": "Alpha"}, "b": {"voice": "Beta"}}},
    }
    resolutions = {
        cast_resolution_key(
            {"voice": voice}, f'cast:["characters","{character}"]', schema_version=2
        ): {"voice": voice}
        for character, voice in (("a", "Alpha"), ("b", "Beta"))
    }
    xml = f'<segment id="{identifier}">{xml_body}</segment>'
    old = build_render_parts(
        text,
        settings,
        speech_xml=xml,
        segment_id=identifier,
        controls=controls,
        apply_binding_at_slot=lambda binding, base, slot: apply_resolved_binding(
            binding, base, resolutions, slot_key=slot, schema_version=2
        ),
    )
    snapshot = {
        "generation_control_snapshot": {
            "schema_version": 2,
            "plan_revision_id": str(uuid4()),
            "controls": controls,
            "resolved_bindings": resolutions,
            "segments": {
                identifier: {
                    "text_hash": content_hash(text),
                    "speech_xml": xml,
                    "voice_binding": None,
                    "source_speaker": None,
                    "subtitle_timed": False,
                }
            },
        }
    }
    current = segment_render_parts(settings, snapshot, identifier, text)

    def primary(parts):
        return [
            {
                "range": [part["start"], part["end"]],
                "text": part["text"],
                "settings": _material_settings({"tts": part["settings"]}),
                "references": [_hash(part["settings"]["voice"])],
                "performance": compile_performance(part["text"], part["settings"]).fingerprint,
            }
            for part in parts
        ]

    assert primary(current) == primary(old)


def test_two_cast_voices_and_fallback_preserve_ordered_alternate_reference_hash(run_project):
    from pandrator.web.plans.generation_audio_identity import source_reference_identity
    from pandrator.web.settings.settings_policy import stable_hash as _hash

    g = run_project
    identifier = cast_setup(g, fallback=True, two_sources=True)
    prepared = freeze(g)
    snapshot = prepared["frozen_snapshot"]
    with g.p.r.f.case.database.snapshot_session() as session:
        segment = plan_blocks.block_by_id(session, identifier)
        rendered = segment_render_parts(
            performance_runtime_settings(snapshot), snapshot, identifier, segment.text
        )
    assert len(rendered) == 3 and len(prepared["_speech_preparation"]._materials) == 2
    alternate = [[_hash(source_reference_identity(part["settings"]))] for part in rendered]
    primary = [
        [
            _hash(
                {
                    "retained_content_hash": part["settings"][PROJECT_SPEECH_INPUT_KEY][
                        "content_hash"
                    ]
                }
            )
        ]
        for part in rendered
    ]
    identity = snapshot["generation_audio_identities"][identifier]
    assert identity["voice_reference_hash"] == _hash(primary)
    assert identity["source_voice_reference_hash"] == _hash(alternate)
    assert identity["source_voice_reference_hash"] != _hash(
        [alternate[1], alternate[0], alternate[2]]
    )
    publish(g, prepared)


def test_current_and_history_physical_reuse_tracks_changed_source(run_project, monkeypatch):
    g, p = run_project, run_project.p
    defaults(p, voice_mode_version=0)
    physical(g, {"voice_id": p.r.voice["id"]})
    result = publish(g, freeze(g))
    transport(monkeypatch)
    handlers = p.r.f.case.app.extensions["pandrator"]["workflow_handlers"]
    worker = Worker(p.r.f.services.jobs, "physical-current-history", handlers.handlers())
    assert worker.run_once()
    current = g.service.list_segments(p.source["id"])["items"][0]
    history = g.service.list_segments(p.source["id"], generation_run_id=result["id"])["items"][0]
    assert current["has_reusable_take"] and history["has_reusable_take"], (
        current["audio_reuse_reason"],
        history["audio_reuse_reason"],
    )
    with p.r.f.case.database.immediate_session() as session:
        session.get_one(m.VoiceSample, p.r.sid).transcript = "Changed physical source transcript."
    current = g.service.list_segments(p.source["id"])["items"][0]
    history = g.service.list_segments(p.source["id"], generation_run_id=result["id"])["items"][0]
    assert not current["has_reusable_take"] and history["has_reusable_take"]


@pytest.mark.parametrize(
    "alternate,expected",
    [
        (
            {"voice_id": "selected", "voice": " selected-alias ", "speaker": "unused"},
            {"voice_id": "selected", "voice": "selected-alias"},
        ),
        ({"voice_id": " ", "voice": " ", "speaker": " speaker-alias "}, {"voice": "speaker-alias"}),
        ({"voice": "selected-alias", "speaker": "unused"}, {"voice": "selected-alias"}),
        ({}, {"voice_id": "persisted"}),
    ],
)
def test_selected_raw_voice_precedence_is_finite_and_sparse(alternate, expected):
    from pandrator.web.cast.generation_cast_runtime import segment_voice_binding

    segment = m.GenerationSegment(voice_id="persisted", voice="persisted-alias")
    snapshot = {"tts": {"voice_mode_version": 0}, "selected_segment_override": {"tts": alternate}}
    assert segment_voice_binding(segment, snapshot) == expected


def test_metadata_preview_keeps_complete_cast_metadata_without_staging(run_project, monkeypatch):
    g, p = run_project, run_project.p
    defaults(p, voice_mode_version=0)
    plan = g.service.create_plan(
        p.source["id"],
        source_revision_id=None,
        settings={},
        segments=[
            {"text": "First metadata choice.", "voice": "workshop-reference"},
            {"text": "Second metadata choice.", "voice": "workshop-reference"},
        ],
    )
    g.revision = plan["active_revision_id"]
    ids = segment_ids(g)
    monkeypatch.setattr(
        preparation,
        "capture_speech_selection",
        lambda *_a, **_k: pytest.fail("metadata preview captured"),
    )
    # What ``project_operations`` prepares: a start of every block, no staged
    # speech inputs.
    prepared = freeze(g, retain_speech_inputs=False)
    assert "_speech_preparation" not in prepared
    frozen = prepared["frozen_snapshot"]["generation_control_snapshot"]
    assert len(frozen["resolved_bindings"]) == 2
    assert set(frozen["segments"]) == set(ids)
    assert input_paths(p) == []


@pytest.mark.parametrize("requested_index", [0, 1])
def test_shared_cast_metadata_cannot_bypass_requested_capture(
    run_project, monkeypatch, requested_index
):
    from pandrator.web.plans.generation_audio_identity import IDENTITY_KEY

    g, p = run_project, run_project.p
    cast_setup(g)
    plan = g.service.create_plan(
        p.source["id"],
        source_revision_id=None,
        settings={},
        segments=[
            {"text": "First shared character."},
            {"text": "Second shared character."},
        ],
    )
    g.revision = plan["active_revision_id"]
    ids = segment_ids(g)
    with p.r.f.case.database.immediate_session() as session:
        for identifier in ids:
            segment = plan_blocks.block_by_id(session, identifier)
            segment.speech_plan_json = {
                "speech_xml": f'<segment id="{identifier}">'
                f'<dialogue><speaker ref="a">{segment.text}</speaker></dialogue></segment>'
            }
    prepared = freeze(g, segment_ids=[ids[requested_index]])
    snapshot = prepared["frozen_snapshot"]
    carrier = prepared["_speech_preparation"]
    assert len(carrier._materials) == 1
    resolutions = snapshot["generation_control_snapshot"]["resolved_bindings"]
    assert len(resolutions) == 1
    pin = next(iter(resolutions.values()))[PROJECT_SPEECH_INPUT_KEY]
    assert pin is not None
    result = publish(g, prepared)
    assert len(input_paths(p)) == 2
    with p.r.f.case.database.immediate_session() as session:
        session.delete(session.get_one(m.VoiceSample, p.r.sid))
        session.delete(session.get_one(m.Voice, p.r.voice["id"]))
    p.r.path.unlink()
    with p.r.f.case.database.snapshot_session() as session:
        stored = snapshot["generation_audio_identities"]
        # Only the rendered block has a stored identity; it is the one the job
        # compares, and the frozen pin keeps it equal after the live sources go.
        assert set(stored) == {ids[requested_index]}
        whole = plan_audio_identities(session, g.revision, snapshot, segment_ids=list(stored))
        assert {key: whole[key] for key in stored} == stored
    handlers = p.r.f.case.app.extensions["pandrator"]["workflow_handlers"]
    monkeypatch.setattr(
        handlers,
        "prepare_audio_cpp_voice_reference",
        lambda *_a, **_k: pytest.fail("shared cast used live source bytes"),
    )
    calls = transport(monkeypatch)
    worker = Worker(p.r.f.services.jobs, "shared-cast-ordering", handlers.handlers())
    assert worker.run_once()
    with p.r.f.case.database.snapshot_session() as session:
        run = session.get_one(m.GenerationRun, result["id"])
        job = session.get_one(m.Job, run.job_id)
        assert job.status == "succeeded", job.error_message
        takes = list(
            session.scalars(select(m.AudioTake).where(m.AudioTake.generation_run_id == run.id))
        )
        assert len(takes) == 1 and takes[0].generation_segment_id == ids[requested_index]
        artifact = session.get_one(m.Artifact, takes[0].artifact_id)
        assert artifact.metadata_json[IDENTITY_KEY] == identity_for_storage(
            snapshot["generation_audio_identities"][ids[requested_index]]
        )
    assert len(calls) == 1


def _carried_book(g, monkeypatch, *, texts=None, markups=None):
    """Four audio.cpp blocks with two retained characters, rendered once.

    Block 0 is the narrator's, block 1 has ``a`` alone, block 3 has ``b``
    alone, and the kept blocks hold no narrator part: their carried controls
    are the source's shared ones, untouched by the narrator's own binding.
    ``texts`` and ``markups`` replace the default book when a test needs
    another shape; a markup is keyed by its block's position.
    """
    p = g.p
    defaults(p, casting_enabled=True, performance_enabled=False)
    with p.r.f.case.database.immediate_session() as session:
        save_generation_controls(
            session,
            p.source["id"],
            expected_revision=0,
            characters=[{"id": "a", "display_name": "A"}, {"id": "b", "display_name": "B"}],
            # Both characters resolve the project's own linked reference, so the
            # offline transport answers either one; the pins stay per slot.
            cast={
                "characters": {
                    "a": {"voice_id": p.r.voice["id"]},
                    "b": {"voice": "workshop-reference"},
                }
            },
        )
    if texts is None:
        texts = [
            "The narrator opens the book.",
            "Alpha speaks alone.",
            "Beta speaks alone.",
            "Alpha closes the chapter.",
        ]
    if markups is None:
        markups = {
            1: '<dialogue><speaker ref="a">Alpha speaks alone.</speaker></dialogue>',
            2: '<dialogue><speaker ref="b">Beta speaks alone.</speaker></dialogue>',
            3: '<dialogue><speaker ref="a">Alpha closes the chapter.</speaker></dialogue>',
        }
    plan = g.service.create_plan(
        p.source["id"],
        source_revision_id=None,
        settings={},
        segments=[{"text": text, "language": "en"} for text in texts],
    )
    g.revision = plan["active_revision_id"]
    ids = segment_ids(g)
    with p.r.f.case.database.immediate_session() as session:
        for index, identifier in enumerate(ids):
            plan_blocks.block_by_id(session, identifier).speech_plan_json = {
                "speech_xml": f'<segment id="{identifier}">{markups.get(index, texts[index])}</segment>'
            }
    first = publish(g, freeze(g))
    handlers = p.r.f.case.app.extensions["pandrator"]["workflow_handlers"]
    transport(monkeypatch)
    worker = Worker(p.r.f.services.jobs, "narrowed-carried-cast", handlers.handlers())
    assert worker.run_once()
    with p.r.f.case.database.snapshot_session() as session:
        assert session.get_one(m.GenerationRun, first["id"]).status == "completed"
    return ids, first["id"]


def _set_missing(g, identifiers):
    with g.p.r.f.case.database.immediate_session() as session:
        for identifier in identifiers:
            plan_blocks.block_by_id(session, identifier).status = "ready"


# A run with this pause freezes the cast of every block, whatever it renders.
_VOICE_CHANGE_PAUSE = {"audio": {"voice_change_silence_ms": 300}}


def _start_from(g, monkeypatch, source_id):
    """Prepare and publish one missing-only start from a run's saved settings."""
    prepared = _prepare_from(g, monkeypatch, source_id)
    result = publish(g, prepared)
    with g.p.r.f.case.database.snapshot_session() as session:
        stored = session.get_one(m.GenerationRun, result["id"]).settings_snapshot_json
    return stored["generation_control_snapshot"]


def _start_from_current(g):
    """Publish one missing-only start from the current settings; its cast snapshot."""
    result = publish(g, freeze(g, missing_only=True))
    with g.p.r.f.case.database.snapshot_session() as session:
        stored = session.get_one(m.GenerationRun, result["id"]).settings_snapshot_json
    return stored["generation_control_snapshot"]


def _pin_hashes(snapshot, identifier):
    """The content hash of every retained pin a block's resolutions hold."""
    from pandrator.web.cast.generation_cast_runtime import segment_cast_snapshot

    hashes = []
    for value in (segment_cast_snapshot(snapshot, identifier)["resolved_bindings"] or {}).values():
        pin = value.get(PROJECT_SPEECH_INPUT_KEY) if isinstance(value, dict) else None
        if isinstance(pin, dict):
            hashes.append(pin.get("content_hash"))
    return sorted(hashes)


def _prepare_from(g, monkeypatch, source_id):
    """Prepare one missing-only start from a run's saved settings, watching the carry."""
    from pandrator.web.plans import speech_plan_workspace

    seen = {}
    real = speech_plan_workspace.freeze_speech_snapshot

    def spy(*args, **kwargs):
        seen["carried"] = kwargs.get("_carried_cast_snapshot")
        return real(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(speech_plan_workspace, "freeze_speech_snapshot", spy)
        prepared = g.service.prepare_start(
            g.p.source["id"],
            missing_only=True,
            settings_source_run_id=source_id,
        )
    assert prepared["settings_source_mode"] in {"legacy_run", "run", "matching_run"}
    assert seen.get("carried") is not None
    return prepared


def _started_run(g, monkeypatch, source_id, name):
    """Prepare, publish and run one missing-only start from a run's settings."""
    return _run(g, monkeypatch, _prepare_from(g, monkeypatch, source_id), name)


def _started_missing(g, monkeypatch, name, run_override=None):
    """Prepare, publish and run one missing-only start from the current settings."""
    return _run(g, monkeypatch, freeze(g, missing_only=True, run_override=run_override), name)


def _run(g, monkeypatch, prepared, name):
    """Publish one prepared start, run its job, return its cast snapshot and ID."""
    result = publish(g, prepared)
    handlers = g.p.r.f.case.app.extensions["pandrator"]["workflow_handlers"]
    transport(monkeypatch)
    worker = Worker(g.p.r.f.services.jobs, name, handlers.handlers())
    assert worker.run_once()
    with g.p.r.f.case.database.snapshot_session() as session:
        run = session.get_one(m.GenerationRun, result["id"])
        assert run.status == "completed", run.error_message
        return run.settings_snapshot_json["generation_control_snapshot"], result["id"]


_BREEZE = "breeze_tts_2_q8_0"


@pytest.mark.parametrize(
    ("model", "library", "narrator", "replaced"),
    [
        pytest.param(_BREEZE, "reviewed", "alias", True, id="breeze"),
        pytest.param(_BREEZE, "reviewed", "managed", True, id="breeze-managed-narrator"),
        pytest.param(_BREEZE, "deleted", "alias", False, id="breeze-voice-deleted"),
        pytest.param(_BREEZE, "unreadable", "alias", False, id="breeze-no-library-access"),
        pytest.param(_BREEZE, "broken", "alias", False, id="breeze-recording-changed-on-disk"),
        pytest.param(
            MODEL, "reviewed", "alias", False, id="model-that-clones-without-a-transcript"
        ),
        pytest.param(
            "fish_audio_s2_pro_q8_0", "reviewed", "alias", False, id="transcript-typed-in-options"
        ),
    ],
)
def test_voices_saved_before_their_transcript_was_reviewed_get_it_when_the_model_needs_it(
    run_project,
    monkeypatch,
    model,
    library,
    narrator,
    replaced,
):
    from pandrator.web.access.contracts import AccessDenied
    from pandrator.web.cast import generation_cast_runtime, project_speech_reference_capture
    from tests.test_project_cast_retention import references
    from tests.test_project_cast_retention import save as save_cast
    from tests.test_project_tts_retention import save as save_narrator
    from tests.test_settings_workspace_access import put

    g, p = run_project, run_project.p
    users = p.r.f.users
    services = body(
        users.owner.get(
            "/api/v1/settings/services.tts",
            headers=users.oh,
            query_string={"workspace_id": users.workspace_id},
        )
    )
    services["value"]["provider_configs"][0]["models"] = [MODEL, model]
    body(
        put(
            users.owner,
            users.oh,
            "services.tts",
            services["value"],
            revision=services["revision"],
            workspace=users.workspace_id,
        )
    )
    with p.r.f.case.database.immediate_session() as session:
        sample = session.get_one(m.VoiceSample, p.r.sid)
        transcript = sample.transcript
        if narrator == "managed":
            sample.transcript, sample.transcript_language = (
                " ",
                "en",
            )  # Reviewed while blank is no transcript either.
        else:
            sample.transcript_reviewed = False
    renders = model != _BREEZE
    typed = {"audio_cpp_options": {"reference_text": "Typed words."}} if "fish" in model else {}
    narration = {
        "service": "audio_cpp",
        "model": model,
        "voice": "workshop-reference",
        "language": "en",
        "casting_enabled": True,
        "performance_enabled": False,
        **typed,
        **({"voice_id": p.r.voice["id"]} if narrator == "managed" else {}),
    }
    body(save_narrator(p, narration))
    narrator_path = p.path
    p.path = f"/api/v1/sessions/{p.source['id']}/generation-controls"
    cast = {
        "characters": [{"id": "a", "display_name": "A"}],
        "cast": {"characters": {"a": {"voice_id": p.r.voice["id"]}}},
    }
    body(save_cast(p, cast))
    # A cast character and the narrator, with a voice written in the markup between
    # them. That one has no saved copy: every new start captures it afresh.
    text = f"Alpha speaks. {'An aside. ' if replaced else ''}Narrator closes."
    identifier = segment_ids(g)[0]
    with p.r.f.case.database.immediate_session() as session:
        segment = plan_blocks.block_by_id(session, identifier)
        segment.text = text
        segment.speech_plan_json = {
            "speech_xml": f'<segment id="{identifier}"><dialogue>'
            '<speaker ref="a">Alpha speaks.</speaker></dialogue> '
            + ('<span voice="workshop-reference">An aside.</span> ' if replaced else "")
            + "Narrator closes.</segment>"
        }
    saved = references(p)
    old = {slot: row.pin["content_hash"] for slot, row in saved.items()}
    assert set(old) == {"tts", "cast:" + json.dumps(["characters", "a"], separators=(",", ":"))}

    def pins(snapshot):
        return {
            part["settings"][PROJECT_SPEECH_INPUT_KEY]["content_hash"]
            for part in segment_render_parts(
                performance_runtime_settings(snapshot), snapshot, identifier, text
            )
        }

    # Not reviewed yet: the saved voices are all there is, and Breeze refuses them unsent.
    calls = transport(monkeypatch, transcript="Typed words." if typed else "")
    first = publish(g, freeze(g))
    handlers = p.r.f.case.app.extensions["pandrator"]["workflow_handlers"]
    worker = Worker(p.r.f.services.jobs, "unreviewed-voices", handlers.handlers())
    assert worker.run_once()
    with p.r.f.case.database.snapshot_session() as session:
        run = session.get_one(m.GenerationRun, first["id"])
        assert pins(run.settings_snapshot_json) == set(old.values())
        error = session.scalar(select(m.Job.error_message).where(m.Job.kind == "generation.run"))
    if renders:
        assert run.status == "completed" and len(calls) == 2
        _set_missing(g, [identifier])
    else:
        assert run.status == "failed" and not calls
        assert "'Retained workshop voice'" in error and "after 1 attempt" in error

    with p.r.f.case.database.immediate_session() as session:
        sample = session.get_one(m.VoiceSample, p.r.sid)
        sample.transcript, sample.transcript_reviewed = transcript, True
        if library == "deleted":
            session.delete(sample)
            session.delete(session.get_one(m.Voice, p.r.voice["id"]))
    if library == "broken":
        p.r.path.write_bytes(p.r.path.read_bytes()[:-2])
    elif library == "unreadable":

        def denied(*_args, **_kwargs):
            raise AccessDenied

        monkeypatch.setattr(generation_cast_runtime, "require_current_voice_library_read", denied)

    # A start from the current voices and one that carries the first run's agree.
    current = freeze(g)
    fresh = pins(current["frozen_snapshot"])
    g.service.cleanup_prepared_start(current)
    assert fresh.isdisjoint(old.values()) if replaced else fresh == set(old.values())
    carried = _prepare_from(g, monkeypatch, first["id"])
    assert pins(carried["frozen_snapshot"]) == fresh

    def save_both(suffix):
        revision = p.r.f.services.generation.settings.get(p.source["id"], "tts")["revision"]
        with p.r.f.case.database.snapshot_session() as session:
            controls = get_generation_controls(session, p.source["id"])["revision"]
        body(save_cast(p, cast, revision=controls, key=f"cast-{suffix}"))
        body(
            save_narrator(
                SimpleNamespace(r=p.r, path=narrator_path),
                narration,
                revision=revision,
                key=f"narrator-{suffix}",
            )
        )

    g.service.cleanup_prepared_start(carried)
    if narrator == "managed":
        # Audio from the reviewed voice stays current: from a start that captures
        # nothing while the project still holds the old copies, then from one that
        # captures the voice and leaves it in the project.
        for name in ("live-voice", "captured-voice"):
            prepared = (
                freeze(g, retain_speech_inputs=False)
                if name == "live-voice"
                else _prepare_from(g, monkeypatch, first["id"])
            )
            assert [
                PROJECT_SPEECH_INPUT_KEY in part["settings"]
                for part in parts(prepared, identifier, text)
            ] == [name == "captured-voice"] * 3
            transport(monkeypatch)
            _run(g, monkeypatch, prepared, name)
            preview = body(
                p.r.f.users.alice.post(
                    f"/api/v1/sessions/{p.source['id']}/generation-recast/preview",
                    json={},
                    headers=p.r.f.users.ah,
                )
            )
            assert [
                item["changed_count"] for item in preview["selectors"] if item["affected_count"]
            ] == [0, 0], name
            _set_missing(g, [identifier])
            kept = references(p)
            assert (
                kept == saved
                if name == "live-voice"
                else ({row.pin["content_hash"] for row in kept.values()} == fresh)
            )
    save_both("after-review")
    after = references(p)
    assert {row.pin["content_hash"] for row in after.values()} == fresh
    assert after == saved or replaced

    # A copy with a transcript, or a model that needs none, never reads the library.
    with monkeypatch.context() as patch:
        for module in (generation_cast_runtime, project_speech_reference_capture):
            patch.setattr(
                module, "capture_speech_input", lambda *_a, **_k: pytest.fail("library read")
            )
        if library == "reviewed":
            save_both("again")
            assert references(p) == after
    if replaced:
        # With the library voice gone, the project's own copy still beats the first run's.
        with p.r.f.case.database.immediate_session() as session:
            session.delete(session.get_one(m.VoiceSample, p.r.sid))
            session.delete(session.get_one(m.Voice, p.r.voice["id"]))
        carried = _prepare_from(g, monkeypatch, first["id"])
        spoken = parts(carried, identifier, text)
        assert {
            part["settings"][PROJECT_SPEECH_INPUT_KEY]["content_hash"]
            for part in (spoken[0], spoken[-1])
        } <= fresh
        g.service.cleanup_prepared_start(carried)


def _audio_reasons(g, ids):
    items = g.service.list_segments(g.p.source["id"])["items"]
    reasons = {item["id"]: item["audio_reuse_reason"] for item in items}
    return [reasons[identifier] for identifier in ids]


def _recast_changes(g):
    p = g.p
    preview = body(
        p.r.f.users.alice.post(
            f"/api/v1/sessions/{p.source['id']}/generation-recast/preview",
            json={},
            headers=p.r.f.users.ah,
        )
    )
    return [item["changed_count"] for item in preview["selectors"] if item["affected_count"]]


def _saved_cast_book(g, model=MODEL):
    """A character and a narrated block, with both voices saved in the project."""
    from tests.test_project_cast_retention import save as save_cast
    from tests.test_project_tts_retention import save as save_narrator
    from tests.test_settings_workspace_access import put

    p, users = g.p, g.p.r.f.users
    if model != MODEL:
        services = body(
            users.owner.get(
                "/api/v1/settings/services.tts",
                headers=users.oh,
                query_string={"workspace_id": users.workspace_id},
            )
        )
        services["value"]["provider_configs"][0]["models"] = [MODEL, model]
        body(
            put(
                users.owner,
                users.oh,
                "services.tts",
                services["value"],
                revision=services["revision"],
                workspace=users.workspace_id,
            )
        )
    body(
        save_narrator(
            p,
            {
                "service": "audio_cpp",
                "model": model,
                "voice": "workshop-reference",
                "language": "en",
                "casting_enabled": True,
                "performance_enabled": False,
            },
        )
    )
    p.path = f"/api/v1/sessions/{p.source['id']}/generation-controls"
    body(
        save_cast(
            p,
            {
                "characters": [{"id": "a", "display_name": "A"}],
                "cast": {"characters": {"a": {"voice_id": p.r.voice["id"]}}},
            },
        )
    )
    texts = ["Alpha speaks alone.", "The narrator speaks here."]
    plan = g.service.create_plan(
        p.source["id"],
        source_revision_id=None,
        settings={},
        segments=[{"text": text, "language": "en"} for text in texts],
    )
    g.revision = plan["active_revision_id"]
    ids = segment_ids(g)
    spoken = (f'<dialogue><speaker ref="a">{texts[0]}</speaker></dialogue>', texts[1])
    with p.r.f.case.database.immediate_session() as session:
        for identifier, inner in zip(ids, spoken, strict=True):
            plan_blocks.block_by_id(session, identifier).speech_plan_json = {
                "speech_xml": f'<segment id="{identifier}">{inner}</segment>'
            }
    return ids


def _library_transcript(g, *, reviewed, text=None):
    with g.p.r.f.case.database.immediate_session() as session:
        sample = session.get_one(m.VoiceSample, g.p.r.sid)
        sample.transcript_reviewed = reviewed
        sample.transcript = text or sample.transcript


def test_finished_narration_in_a_cast_project_keeps_its_saved_narrator(run_project, monkeypatch):
    """The project's own narrator copy is what a cast run speaks with, and what it is judged by."""
    g = run_project
    ids = _saved_cast_book(g)
    _run(g, monkeypatch, freeze(g), "saved-narrator")
    assert _audio_reasons(g, ids) == ["reusable", "reusable"]
    assert _recast_changes(g) == [0, 0]
    # The library moving on changes neither voice; another narrator changes only its own.
    _library_transcript(g, reviewed=True, text="A transcript corrected later.")
    assert _audio_reasons(g, ids) == ["reusable", "reusable"]
    second_reference(g.p)
    defaults(g.p, voice="second-reference")
    reasons = _audio_reasons(g, ids)
    assert reasons[0] == "reusable" and reasons[1] != "reusable"
    again = freeze(g, stale_only=True)
    assert list(again["requested_segment_ids"]) == ids[1:]
    g.service.cleanup_prepared_start(again)


def test_a_start_keeps_the_reviewed_voice_in_the_project(run_project, monkeypatch):
    """Without it, finished audio would follow every later change in the voice library."""
    from tests.test_project_cast_retention import references

    g = run_project
    _library_transcript(g, reviewed=False)
    ids = _saved_cast_book(g, _BREEZE)
    refused = references(g.p)
    _library_transcript(g, reviewed=True)
    snapshot, _run_id = _run(g, monkeypatch, freeze(g), "reviewed-voice")
    assert _audio_reasons(g, ids) == ["reusable", "reusable"]
    kept = references(g.p)
    assert kept.keys() == refused.keys()
    spoken = {
        resolved[PROJECT_SPEECH_INPUT_KEY]["content_hash"]
        for resolved in snapshot["resolved_bindings"].values()
    }
    assert {row.pin["content_hash"] for row in kept.values()} == spoken
    assert all(row.revision == refused[slot].revision + 1 for slot, row in kept.items())

    _library_transcript(g, reviewed=True, text="A transcript corrected later.")
    assert _audio_reasons(g, ids) == ["reusable", "reusable"]
    _library_transcript(g, reviewed=False)
    assert _audio_reasons(g, ids) == ["reusable", "reusable"]
    with g.p.r.f.case.database.immediate_session() as session:
        session.delete(session.get_one(m.VoiceSample, g.p.r.sid))
        session.delete(session.get_one(m.Voice, g.p.r.voice["id"]))
    assert _audio_reasons(g, ids) == ["reusable", "reusable"]
    # The next start speaks with the kept copies and writes them no further.
    _set_missing(g, ids)
    _run(g, monkeypatch, freeze(g), "kept-voice")
    assert references(g.p) == kept


def test_a_queued_start_without_edit_rights_leaves_the_saved_copies(run_project, monkeypatch):
    """The run speaks with the reviewed voice; changing the project stays an edit, in a job too."""
    from tests.test_project_cast_retention import references

    g = run_project
    p, users = g.p, g.p.r.f.users
    _library_transcript(g, reviewed=False)
    ids = _saved_cast_book(g, _BREEZE)
    refused = references(p)
    _library_transcript(g, reviewed=True)
    _token, run_only = scoped_token(
        p.r.f.case, users.alice_id, {"app.read", "app.run"}, workspace=users.workspace_id
    )
    queued = body(
        users.alice.post(
            f"/api/v1/sessions/{p.source['id']}/generation-admissions",
            json={},
            headers={**run_only, "Idempotency-Key": "run-only-admission"},
        ),
        202,
    )
    handlers = p.r.f.case.app.extensions["pandrator"]["workflow_handlers"]
    transport(monkeypatch)
    worker = Worker(p.r.f.services.jobs, "run-only-admission", handlers.handlers())
    assert worker.run_once() and worker.run_once()
    admission = p.r.f.services.jobs.get(queued["id"])
    assert admission.status == "succeeded", admission.error_message
    with p.r.f.case.database.snapshot_session() as session:
        run = session.get_one(m.GenerationRun, admission.result_json["generation_run_id"])
        assert run.status == "completed"
    assert _audio_reasons(g, ids) == ["reusable", "reusable"]
    assert references(p) == refused


def test_a_start_leaves_a_blocks_own_saved_voice_to_the_plan(run_project, monkeypatch):
    """That copy is part of the plan the run froze: replacing it would stop the run."""
    from tests.test_project_cast_retention import references

    g = run_project
    p, users = g.p, g.p.r.f.users
    _library_transcript(g, reviewed=False)
    ids = _saved_cast_book(g, _BREEZE)
    body(
        users.alice.patch(
            f"/api/v1/generation-segments/{ids[1]}",
            json={"voice_id": p.r.voice["id"]},
            headers={**users.ah, "Idempotency-Key": "own-block-voice", "If-Match": '"1"'},
        )
    )
    refused = references(p)
    own = f"segment:{ids[1]}"
    assert own in refused
    _library_transcript(g, reviewed=True)
    _run(g, monkeypatch, freeze(g), "own-block-voice")
    assert _audio_reasons(g, ids) == ["reusable", "reusable"]
    kept = references(p)
    assert kept[own] == refused[own]
    cast = next(slot for slot in refused if slot.startswith("cast:"))
    assert kept[cast].revision == refused[cast].revision + 1


def test_an_option_for_one_run_does_not_replace_a_voice_the_project_can_use(
    run_project, monkeypatch
):
    """VoxCPM2 needs the transcript for ultimate cloning alone, which this project does not use."""
    from tests.test_project_cast_retention import references

    model = "voxcpm2_q8_0"
    g = run_project
    _library_transcript(g, reviewed=False)
    ids = _saved_cast_book(g, model)
    transport(monkeypatch, transcript="")
    first = publish(g, freeze(g))
    handlers = g.p.r.f.case.app.extensions["pandrator"]["workflow_handlers"]
    assert Worker(g.p.r.f.services.jobs, "plain-cloning", handlers.handlers()).run_once()
    with g.p.r.f.case.database.snapshot_session() as session:
        assert session.get_one(m.GenerationRun, first["id"]).status == "completed"
    healthy = references(g.p)
    _library_transcript(g, reviewed=True)
    prepared = freeze(
        g,
        segment_ids=ids[1:],
        operation="regenerate",
        run_override={"tts": {"audio_cpp_model_settings": {model: {"ultimate_clone": True}}}},
    )
    _run(g, monkeypatch, prepared, "ultimate-cloning-once")
    assert references(g.p) == healthy
    assert _audio_reasons(g, ids)[0] == "reusable"


def _narration_book(g, monkeypatch):
    """Five narration blocks and one character alone, rendered once.

    The last block is ``a``'s alone. The narration blocks are marked, started
    and kept by the carried starts below. The project keeps no saved narrator
    reference, so a start that keeps a narration block records the four pin
    keys as absent: it binds the narrator for the blocks it renders only.
    """
    texts = [f"Narrated block {index}." for index in range(1, 6)]
    texts.append("Alpha speaks alone.")
    ids, run_id = _carried_book(
        g,
        monkeypatch,
        texts=texts,
        markups={
            5: '<dialogue><speaker ref="a">Alpha speaks alone.</speaker></dialogue>',
        },
    )
    with g.p.r.f.case.database.immediate_session() as session:
        stored = session.get(m.ProjectSpeechReference, (g.p.source["id"], "tts"))
        if stored is not None:
            session.delete(stored)
    return ids, run_id


def test_a_carried_narration_block_without_a_pin_binds_the_project_reference(
    run_project,
    monkeypatch,
):
    """A kept narration block's recorded absent pins no longer refuse the start."""
    g, p = run_project, run_project.p
    ids, _first = _narration_book(g, monkeypatch)
    narration = ids[:5]

    _set_missing(g, [narration[1], narration[2]])
    # With a voice-change pause the start freezes every block, so it stores an
    # entry for the block B renders as well as for the ones it renders itself.
    carried_a, run_a = _started_missing(
        g,
        monkeypatch,
        "carried-absent-pin-a",
        _VOICE_CHANGE_PAUSE,
    )
    # The shape this start depends on: A stored an entry for the block B will
    # render, and A never bound that block's narrator, so its four pin keys
    # are recorded as absent.
    kept = carried_a["segments"][narration[3]]
    recorded = kept["controls"]["_base_voice_settings"]
    assert PROJECT_SPEECH_INPUT_KEY in recorded
    assert recorded[PROJECT_SPEECH_INPUT_KEY] is None

    _set_missing(g, [narration[3]])
    carried_b, run_b = _started_run(g, monkeypatch, run_a, "carried-absent-pin-b")
    entry = carried_b["segments"][narration[3]]
    base = entry["controls"]["_base_voice_settings"]
    assert isinstance(base[PROJECT_SPEECH_INPUT_KEY], dict)
    assert isinstance(base[PROJECT_SPEECH_BINDING_KEY], dict)
    with p.r.f.case.database.snapshot_session() as session:
        takes = list(
            session.scalars(
                select(m.AudioTake).where(
                    m.AudioTake.generation_run_id == run_b,
                )
            )
        )
    assert [take.generation_segment_id for take in takes] == [narration[3]]


def test_a_carried_narration_block_with_a_pin_keeps_it(run_project, monkeypatch):
    """A block the source rendered carries the pin it recorded, unchanged."""
    g, _p = run_project, run_project.p
    ids, _first = _narration_book(g, monkeypatch)
    narration = ids[:5]

    _set_missing(g, [narration[1], narration[2]])
    carried_a, run_a = _started_missing(g, monkeypatch, "carried-own-pin-a")
    _set_missing(g, [narration[1]])
    carried_c, _run_c = _started_run(g, monkeypatch, run_a, "carried-own-pin-c")

    def pin(carried):
        return carried["segments"][narration[1]]["controls"]["_base_voice_settings"][
            PROJECT_SPEECH_INPUT_KEY
        ]

    assert pin(carried_a) is not None
    assert pin(carried_c) == pin(carried_a)


def test_a_carried_start_raises_no_reference_binding_error(run_project, monkeypatch):
    """Preparing B binds every block it renders without a swallowed error."""
    from pandrator.web.cast import project_tts_settings

    g, _p = run_project, run_project.p
    ids, _first = _narration_book(g, monkeypatch)
    narration = ids[:5]

    _set_missing(g, [narration[1], narration[2]])
    carried_a, run_a = _started_missing(
        g,
        monkeypatch,
        "carried-no-error-a",
        _VOICE_CHANGE_PAUSE,
    )
    # B depends on this shape without saying so: A stored an entry for the
    # block B renders whose narrator was never bound.
    recorded = carried_a["segments"][narration[3]]["controls"]["_base_voice_settings"]
    assert PROJECT_SPEECH_INPUT_KEY in recorded
    assert recorded[PROJECT_SPEECH_INPUT_KEY] is None
    _set_missing(g, [narration[3]])
    raised = []
    real = project_tts_settings.bind_project_tts_reference

    def recording(*args, **kwargs):
        try:
            return real(*args, **kwargs)
        except ValueError as error:
            raised.append(str(error))
            raise

    with monkeypatch.context() as patch:
        patch.setattr(project_tts_settings, "bind_project_tts_reference", recording)
        _carried_b, _run_b = _started_run(g, monkeypatch, run_a, "carried-no-error-b")
    assert raised == []


def test_a_start_from_a_narrowed_run_does_not_carry_a_block_it_kept(run_project, monkeypatch):
    """A block the source run kept is frozen as the cast and the plan are now.

    The start renders block 1, which the source froze, and block 2, which it
    kept: block 1 is carried exactly as from the whole source, and block 2's
    entry is the one a missing-only start with the current settings stores.
    """
    from tests.web_test_support import narrow_stored_run

    g, p = run_project, run_project.p
    database = p.r.f.case.database
    ids, source_id = _carried_book(g, monkeypatch)
    _set_missing(g, [ids[1], ids[2]])
    whole = _start_from(g, monkeypatch, source_id)
    original = narrow_stored_run(database, source_id, ids[:2])
    try:
        _set_missing(g, [ids[1], ids[2]])
        narrowed = _start_from(g, monkeypatch, source_id)
    finally:
        with database.immediate_session() as session:
            session.get_one(m.GenerationRun, source_id).settings_snapshot_json = original
    _set_missing(g, [ids[1], ids[2]])
    current = _start_from_current(g)
    # Block 1 is inside the cut scope and carried as from the whole source.
    carried = narrowed["segments"][ids[1]]
    reference = whole["segments"][ids[1]]
    for key in ("controls", "speech_xml", "voice_binding", "source_speaker"):
        assert carried.get(key) == reference.get(key), key
    assert carried.get("resolved_bindings") == reference.get("resolved_bindings")
    assert carried["resolved_bindings"]

    # Block 2 is outside it: its entry is the current settings' entry for the
    # same state, and the source's shared controls are not stored at all.
    outside = narrowed["segments"][ids[2]]
    live = current["segments"][ids[2]]
    for key in ("speech_xml", "voice_binding", "source_speaker"):
        assert outside.get(key) == live.get(key), key
    assert _pin_hashes(narrowed, ids[2]) == _pin_hashes(current, ids[2])
    assert _pin_hashes(current, ids[2])
    assert original["generation_control_snapshot"]["controls"]
    assert "controls" not in outside and "controls" not in live
    # The source's own shared map is what a by-slot carry would have taken.
    assert _pin_hashes(original["generation_control_snapshot"], ids[2])

    # A source without a scope checks only the blocks the start renders: the
    # kept block 3 is not looked at, so its missing entry changes nothing, and
    # the rendered block 1's missing entry still refuses. With a voice-change
    # pause every block is frozen, so block 3's missing entry refuses as well.
    unscoped = deepcopy(original)
    del unscoped["generation_control_snapshot"]["segments"][ids[3]]
    with database.immediate_session() as session:
        session.get_one(m.GenerationRun, source_id).settings_snapshot_json = unscoped
    try:
        _set_missing(g, [ids[1], ids[2]])
        prepared = g.service.prepare_start(
            p.source["id"],
            missing_only=True,
            settings_source_run_id=source_id,
        )
        g.service.cleanup_prepared_start(prepared)
        with pytest.raises(ValueError, match="Carried cast text changed after freezing"):
            g.service.prepare_start(
                p.source["id"],
                missing_only=True,
                settings_source_run_id=source_id,
                run_override=_VOICE_CHANGE_PAUSE,
            )
        without_rendered = deepcopy(original)
        del without_rendered["generation_control_snapshot"]["segments"][ids[1]]
        with database.immediate_session() as session:
            session.get_one(m.GenerationRun, source_id).settings_snapshot_json = without_rendered
        with pytest.raises(ValueError, match="Carried cast text changed after freezing"):
            g.service.prepare_start(
                p.source["id"],
                missing_only=True,
                settings_source_run_id=source_id,
            )
    finally:
        with database.immediate_session() as session:
            session.get_one(m.GenerationRun, source_id).settings_snapshot_json = original


def test_a_start_from_a_narrowed_run_renders_a_block_with_a_character_added_since(
    run_project,
    monkeypatch,
):
    """A block the source kept is frozen live, so a character added since speaks.

    Carried by slot, the block would take the source's character list, which
    does not know the new character its markup names.
    """
    from pandrator.web.cast.generation_controls import get_generation_controls
    from tests.web_test_support import narrow_stored_run

    g, p = run_project, run_project.p
    database = p.r.f.case.database
    ids, source_id = _carried_book(g, monkeypatch)
    narrow_stored_run(database, source_id, ids[:2])
    with database.immediate_session() as session:
        controls = get_generation_controls(session, p.source["id"])
        save_generation_controls(
            session,
            p.source["id"],
            expected_revision=controls["revision"],
            characters=[
                *controls["characters"],
                {"id": "c", "display_name": "C"},
            ],
            cast={
                "characters": {**controls["cast"]["characters"], "c": {"voice_id": p.r.voice["id"]}}
            },
        )
        plan_blocks.block_by_id(session, ids[2]).speech_plan_json = {
            "speech_xml": (
                f'<segment id="{ids[2]}">'
                '<dialogue><speaker ref="c">Beta speaks alone.</speaker></dialogue>'
                "</segment>"
            )
        }
    _set_missing(g, [ids[2]])
    carried, run_id = _started_run(g, monkeypatch, source_id, "carried-added-character")
    entry = carried["segments"][ids[2]]
    assert 'speaker ref="c"' in entry["speech_xml"]
    with database.snapshot_session() as session:
        takes = list(
            session.scalars(
                select(m.AudioTake).where(
                    m.AudioTake.generation_run_id == run_id,
                )
            )
        )
    assert [take.generation_segment_id for take in takes] == [ids[2]]


def test_a_start_from_a_run_of_some_blocks_carries_only_what_it_froze(
    run_project,
    monkeypatch,
):
    """Run B carries block 1 from run A and freezes block 2, which A kept.

    Run A renders blocks 0 and 1 and freezes those two; run B, started from A's
    saved settings, renders blocks 1 and 2. Block 1 is carried as from A, and
    block 2, which A never froze, is frozen as the cast and the plan are now.
    A stale-only preview from B's settings judges blocks 1 and 2 as frozen and
    names the block B did not freeze.
    """
    from pandrator.web.cast.generation_cast_runtime import segment_cast_snapshot

    def pins(snapshot, identifier):
        resolutions = segment_cast_snapshot(snapshot, identifier)["resolved_bindings"] or {}
        return {key: value.get(PROJECT_SPEECH_INPUT_KEY) for key, value in resolutions.items()}

    g, p = run_project, run_project.p
    ids, _source = _carried_book(g, monkeypatch)

    _set_missing(g, [ids[0], ids[1]])
    carried_a, run_a = _started_missing(g, monkeypatch, "carried-of-some-a")
    assert carried_a["scope"] == sorted([ids[0], ids[1]])

    _set_missing(g, [ids[1], ids[2]])
    carried_b, run_b = _started_run(g, monkeypatch, run_a, "carried-of-some-b")
    assert carried_b["scope"] == sorted([ids[1], ids[2]])
    # Block 1 is inside A's scope: its entry, and `a`'s pin, are A's.
    assert pins(carried_b, ids[1]) == pins(carried_a, ids[1])
    assert pins(carried_b, ids[1])

    # B froze blocks 1 and 2, so a stale-only preview from its settings names
    # the block it did not freeze.
    _set_missing(g, [ids[3]])
    preview = g.service.preview_selection(
        p.source["id"],
        stale_only=True,
        settings_source_run_id=run_b,
    )
    assert preview["generate_count"] == 1
    started = freeze(g, stale_only=True, settings_source_run_id=run_b)
    try:
        assert list(started["requested_segment_ids"]) == [ids[3]]
    finally:
        g.service.cleanup_prepared_start(started)

    # Block 2 is outside A's scope: the entry a start with the current settings
    # freezes for it on this state, and the source's controls are not stored.
    _set_missing(g, [ids[1], ids[2]])
    current = _start_from_current(g)
    outside = carried_b["segments"][ids[2]]
    live = current["segments"][ids[2]]
    for key in ("speech_xml", "voice_binding", "source_speaker"):
        assert outside.get(key) == live.get(key), key
    assert _pin_hashes(carried_b, ids[2]) == _pin_hashes(current, ids[2])
    assert _pin_hashes(current, ids[2])
    assert "controls" not in outside and "controls" not in live


def test_apply_base_voice_settings_follows_a_recorded_entry():
    """One function lays an entry's recorded narrator settings over settings."""
    from pandrator.web.cast.speech_input_contracts import apply_base_voice_settings

    binding = {"adapter": "audio_cpp", "model": "recorded", "voice": "recorded-voice"}
    pin = {"version": 1, "artifact_id": "an-artifact", "content_hash": "0" * 64}
    controls = {
        "_base_voice_settings": {
            "voice": None,
            "speaker": "recorded-speaker",
            "model": "recorded",
            "voice_id": None,
            "_cast_voice_id": {"nested": ["value"]},
            PROJECT_SPEECH_INPUT_KEY: None,
            PROJECT_SPEECH_BINDING_KEY: deepcopy(binding),
            PROJECT_SPEECH_SELECTOR_KEY: "1" * 64,
        }
    }
    settings = {"voice": "inherited", "model": "inherited", "language": "en"}
    apply_base_voice_settings(settings, controls)
    # A recorded None removes the inherited key; a value replaces it.
    assert "voice" not in settings and "voice_id" not in settings
    assert settings["speaker"] == "recorded-speaker" and settings["model"] == "recorded"
    assert settings["language"] == "en"
    # A pin recorded as None beside a binding stays None, so the marker keys of
    # a saved selection remain a complete group.
    assert PROJECT_SPEECH_INPUT_KEY in settings
    assert settings[PROJECT_SPEECH_INPUT_KEY] is None
    assert settings[PROJECT_SPEECH_BINDING_KEY] == binding
    # The value set is a copy: changing it leaves the entry's records alone.
    settings["_cast_voice_id"]["nested"].append("changed")
    assert controls["_base_voice_settings"]["_cast_voice_id"] == {"nested": ["value"]}
    settings[PROJECT_SPEECH_BINDING_KEY]["display_name"] = "Changed"
    assert "display_name" not in controls["_base_voice_settings"][PROJECT_SPEECH_BINDING_KEY]
    # A pinned entry records its pin, and a None binding removes that key too.
    pinned = {
        "_base_voice_settings": {
            **controls["_base_voice_settings"],
            PROJECT_SPEECH_INPUT_KEY: deepcopy(pin),
        }
    }
    settings = {}
    apply_base_voice_settings(settings, pinned)
    assert settings[PROJECT_SPEECH_INPUT_KEY] == pin
    unpinned = {
        "_base_voice_settings": {
            PROJECT_SPEECH_INPUT_KEY: None,
            PROJECT_SPEECH_BINDING_KEY: None,
        }
    }
    settings = {
        "model": "inherited",
        PROJECT_SPEECH_INPUT_KEY: "inherited",
        PROJECT_SPEECH_BINDING_KEY: "inherited",
    }
    apply_base_voice_settings(settings, unpinned)
    assert PROJECT_SPEECH_INPUT_KEY not in settings
    assert PROJECT_SPEECH_BINDING_KEY not in settings
    assert settings["model"] == "inherited"
    # No map, or an empty one, changes nothing.
    for controls_without_base in ({}, {"characters": []}, {"_base_voice_settings": {}}):
        untouched = {"voice": "inherited", PROJECT_SPEECH_INPUT_KEY: "kept"}
        apply_base_voice_settings(untouched, controls_without_base)
        assert untouched == {"voice": "inherited", PROJECT_SPEECH_INPUT_KEY: "kept"}


def run_job(p, name):
    handlers = p.r.f.case.app.extensions["pandrator"]["workflow_handlers"]
    worker = Worker(p.r.f.services.jobs, name, handlers.handlers())
    assert worker.run_once()
    with p.r.f.case.database.snapshot_session() as session:
        job = session.scalar(select(m.Job).where(m.Job.kind == "generation.run"))
        assert job is not None and job.status == "succeeded", (
            job.error_message if job else "missing"
        )
    return worker


def refused_write(value) -> None:
    """One in-place change of a frozen value, whatever container it is."""
    from pandrator.logic.frozen import FrozenList

    if isinstance(value, FrozenList):
        value.append(None)
    else:
        value["changed"] = None


def test_a_cast_job_shares_the_frozen_catalogue_and_cannot_change_it(run_project, monkeypatch):
    p = run_project.p
    cast_setup(run_project)
    publish(run_project, freeze(run_project))
    from pandrator.web.generation import workflow_generation_execution as execution

    shared_fields = ("voice_metadata", "expressive_capabilities", "voice_catalogues")
    received: list[dict] = []
    before: dict[str, str] = {}
    send = execution.synthesize_with_optional_timing

    def recording(provider, text, settings, **options):
        received.append(settings)
        if len(received) == 1:
            # The catalogue as the job first reads it, before its second block.
            profile = settings["provider_configs"][0]
            for field in shared_fields:
                if field in profile:
                    before[field] = json.dumps(profile[field], sort_keys=True, default=str)
        return send(provider, text, settings, **options)

    monkeypatch.setattr(execution, "synthesize_with_optional_timing", recording)
    calls = transport(monkeypatch)
    run_job(p, "shared-catalogue-worker")

    assert len(calls) == 2 and len(received) == 2
    first, second = (item["provider_configs"][0] for item in received)
    assert before
    for field, value in before.items():
        assert first[field] is second[field], field
        # A write into the catalogue a job shares is still refused.
        with pytest.raises(TypeError, match="read-only"):
            refused_write(first[field])
        # Nothing the job read changed: the JSON is what it was before it.
        assert json.dumps(first[field], sort_keys=True, default=str) == value, field

    # Those are the catalogue's own shared values, not copies of them.
    from pandrator.logic import tts_service_catalogue as catalogue

    records = [
        record for built in list(catalogue._service_catalogue_memo.values()) for record in built
    ]
    for field in before:
        assert any(record.get(field) is first[field] for record in records), field


def test_a_take_settings_hash_is_the_hash_of_the_thawed_settings(run_project, monkeypatch):
    p = run_project.p
    cast_setup(run_project)
    from pandrator.web.artifacts.artifacts import ArtifactService

    original = ArtifactService.prepare_registration
    recorded: list[dict] = []

    def prepare(self, path, *, calculate_hash=True, settings=None):
        if settings is not None:
            recorded.append(settings)
        return original(self, path, calculate_hash=calculate_hash, settings=settings)

    monkeypatch.setattr(ArtifactService, "prepare_registration", prepare)
    result = publish(run_project, freeze(run_project))
    calls = transport(monkeypatch)
    run_job(p, "settings-hash-worker")

    assert calls and len(recorded) == 1
    stored = recorded[0]
    from pandrator.logic.frozen import FrozenDict

    assert isinstance(stored["provider_configs"][0]["voice_metadata"], FrozenDict), (
        "the take's settings share the catalogue"
    )
    thawed = deepcopy(stored)
    assert not isinstance(thawed["provider_configs"][0]["voice_metadata"], FrozenDict)
    expected = hashlib.sha256(
        json.dumps(
            thawed,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    ).hexdigest()
    with p.r.f.case.database.snapshot_session() as session:
        take = session.scalar(
            select(m.AudioTake).where(m.AudioTake.generation_run_id == result["id"])
        )
        assert take is not None
        assert take.settings_hash == expected
