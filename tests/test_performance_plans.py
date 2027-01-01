"""End-to-end API sidecars, leases, immutability and frozen context tests."""

import json
import threading
import uuid
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import event, select

from pandrator.logic.speech_markup import parse_speech_markup
from pandrator.logic.speech_performance import compile_performance, content_hash
from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.cast import plan_blocks
from pandrator.web.cast.speech_annotation_records import record_markup
from pandrator.web.db import models as m
from pandrator.web.plans import performance_entries
from pandrator.web.plans import performance_plans as plans
from pandrator.web.plans.generation_audio_identity import AudioIdentityContext
from pandrator.web.plans.generation_performance_snapshot import (
    frozen_semantic_contexts,
    segment_performance_settings,
)
from pandrator.web.plans.speech_plan_preview import preview_speech_segment
from pandrator.web.plans.speech_plan_workspace import freeze_speech_snapshot
from pandrator.web.settings.settings_policy import RevisionConflict
from pandrator_mcp.schemas.performance import CreatePerformancePlanInput


@pytest.fixture
def case(tmp_path):
    bootstrap = BootstrapTokenStore()
    token = bootstrap.issue()
    app = create_app(data_root=tmp_path, testing=True, bootstrap_tokens=bootstrap)
    client = app.test_client()
    headers = {
        "X-CSRF-Token": client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()[
            "csrf_token"
        ]
    }
    svc = app.extensions["pandrator"]
    created = client.post(
        "/api/v1/sessions",
        json={"name": "Performance regression", "workflow_kind": "audiobook"},
        headers=headers,
    )
    assert created.status_code == 201, created.get_json()
    sid = created.get_json()["id"]
    plan = svc["generation"].create_plan(
        sid,
        source_revision_id=None,
        settings={},
        segments=[
            {"text": "The request was rejected.", "speaker": "A"},
            {"text": "Yet this defeat would be temporary.", "speaker": "A"},
            {"text": "Membership doubled soon afterwards.", "speaker": "A"},
        ],
    )
    revision = plan["active_revision_id"]
    with svc["database"].session() as session:
        ids = list(
            session.scalars(
                select(m.GenerationSegment.id)
                .where(m.GenerationSegment.plan_revision_id == revision)
                .order_by(m.GenerationSegment.ordinal)
            )
        )
    base = f"/api/v1/sessions/{sid}/performance-plans"

    def post(path, data=None, key=None, method="post"):
        return getattr(client, method)(
            base + path,
            json=data or {},
            headers={**headers, "Idempotency-Key": key or str(uuid.uuid4())},
        )

    result = {
        "app": app,
        "client": client,
        "headers": headers,
        "services": svc,
        "session_id": sid,
        "revision_id": revision,
        "segment_ids": ids,
        "base": base,
        "post": post,
    }
    yield result
    svc["database"].dispose()


def create(case, **options):
    """A draft in the older pSSML format unless the test asks for markup."""
    options.setdefault("annotation_format", "pssml")
    response = case["post"]("", {"expected_plan_revision_id": case["revision_id"], **options})
    assert response.status_code == 201, response.get_json()
    return response.get_json()


def get(case, plan):
    response = case["client"].get(case["base"] + "/" + plan["id"])
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def edit(case, plan, index=1, instruction="Mark a restrained contrast", locked=True):
    response = case["post"](
        "/" + plan["id"],
        {
            "expected_version": plan["version"],
            "items": [
                {
                    "segment_id": case["segment_ids"][index],
                    "annotation": {
                        "decision": "steer",
                        "delivery": {"instruction": instruction},
                        "locked": locked,
                    },
                }
            ],
        },
        method="patch",
    )
    assert response.status_code == 200, response.get_json()
    return get(case, plan)


def adopt(case, plan):
    response = case["post"](
        "/" + plan["id"] + "/adopt",
        {"expected_version": plan["version"], "accept_unanalysed": True},
    )
    assert response.status_code == 200, response.get_json()
    return get(case, plan)


def test_a_manual_draft_can_be_claimed_by_an_assistant(case):
    """Its batches wait there from the start; without them nothing is left to do."""
    plan = create(case, mode="manual")
    claimed = case["post"]("/" + plan["id"] + "/claim")
    assert claimed.status_code == 200, claimed.get_json()
    claimed = claimed.get_json()
    assert claimed["batch"] is not None, claimed
    assert len(claimed["batch"]["items"]) == get(case, plan)["total"]


def test_manual_plan_adoption_and_immutable_copy(case):
    plan = edit(case, create(case))
    adopted = adopt(case, plan)
    assert adopted["status"] == "adopted"
    assert adopted["analysed_count"] == 3
    settings, _ = case["services"]["workspace_settings"].resolve(case["session_id"])
    assert settings["tts"]["performance_enabled"]
    refused = case["post"](
        "/" + plan["id"],
        {
            "expected_version": adopted["version"],
            "items": [
                {
                    "segment_id": case["segment_ids"][0],
                    "annotation": {"decision": "none"},
                }
            ],
        },
        method="patch",
    )
    assert refused.status_code == 409
    copied = create(case, copy_from_id=plan["id"])
    assert copied["status"] == "draft" and copied["locked_count"] == 1
    assert (
        copied["items"][1]["annotation"]["delivery"]["instruction"] == "Mark a restrained contrast"
    )


def test_create_idempotency_and_invalid_replay(case):
    payload = {"expected_plan_revision_id": case["revision_id"]}
    first = case["post"]("", payload, key="performance-idempotency")
    again = case["post"]("", payload, key="performance-idempotency")
    assert first.status_code == again.status_code == 201
    assert first.get_json()["id"] == again.get_json()["id"]
    assert again.headers["Idempotency-Replayed"] == "true"
    changed = case["post"]("", {**payload, "batch_size": 1}, key="performance-idempotency")
    assert changed.status_code == 409


def test_unauthenticated_and_missing_idempotency_are_rejected(case):
    assert case["app"].test_client().get(case["base"]).status_code == 401
    response = case["client"].post(
        case["base"],
        json={"expected_plan_revision_id": case["revision_id"]},
        headers=case["headers"],
    )
    assert response.status_code == 400


def test_claim_submit_order_strictness_idempotency_and_manual_precedence(case):
    plan = create(case, mode="passive")
    claim = case["post"]("/" + plan["id"] + "/claim").get_json()
    assert claim["batch"]["items"][1]["context"]["before"] == "The request was rejected."
    items = [{"segment_id": key, "annotation": {"decision": "none"}} for key in case["segment_ids"]]
    path = f"/{plan['id']}/batches/{claim['batch_id']}/submit"
    wrong = case["post"](
        path, {"lease_token": claim["lease_token"], "items": list(reversed(items))}
    )
    assert wrong.status_code == 422
    plan = edit(case, get(case, plan))
    correct = case["post"](path, {"lease_token": claim["lease_token"], "items": items})
    assert correct.status_code == 200, correct.get_json()
    repeat = case["post"](path, {"lease_token": claim["lease_token"], "items": items})
    assert repeat.get_json()["replayed"]
    plan = get(case, plan)
    assert plan["items"][1]["annotation"]["locked"]
    assert plan["items"][1]["annotation"]["decision"] == "steer"
    assert case["post"]("/" + plan["id"] + "/claim").get_json()["complete"]


def test_lease_expiry_and_release(case):
    plan = create(case, mode="passive")
    first = case["post"]("/" + plan["id"] + "/claim").get_json()
    assert case["post"]("/" + plan["id"] + "/claim").get_json()["batch"] is None
    with case["services"]["database"].session() as session:
        batch = session.get(m.PerformanceBatch, first["batch_id"])
        batch.lease_expires_at = m.utcnow() - timedelta(seconds=1)
    new = case["post"]("/" + plan["id"] + "/claim").get_json()
    assert new["batch_id"] == first["batch_id"] and new["lease_token"] != first["lease_token"]
    path = f"/{plan['id']}/batches/{new['batch_id']}/release"
    assert case["post"](path, {"lease_token": first["lease_token"]}).status_code == 409
    assert case["post"](path, {"lease_token": new["lease_token"]}).status_code == 200


def test_no_worker_vocalizations_locks_or_text_mutations(case):
    plan = create(case, mode="passive")
    claim = case["post"]("/" + plan["id"] + "/claim").get_json()
    base_items = [
        {"segment_id": key, "annotation": {"decision": "none"}} for key in case["segment_ids"]
    ]
    for invalid in (
        {"decision": "none", "locked": True},
        {"decision": "steer", "events": [{"kind": "laugh"}]},
        {"decision": "none", "text": "Injected speech"},
    ):
        items = [{**item} for item in base_items]
        items[0] = {**items[0], "annotation": invalid}
        response = case["post"](
            f"/{plan['id']}/batches/{claim['batch_id']}/submit",
            {"lease_token": claim["lease_token"], "items": items},
        )
        assert response.status_code == 422, response.get_json()


def test_stale_text_fails_adoption(case):
    plan = create(case)
    with case["services"]["database"].session() as session:
        segment = plan_blocks.block_by_id(session, case["segment_ids"][1])
        segment.text = "Changed source"
    response = case["post"](
        "/" + plan["id"] + "/adopt",
        {"expected_version": plan["version"], "accept_unanalysed": True},
    )
    assert response.status_code == 409
    assert get(case, plan)["stale"]


def test_snapshot_keeps_old_performance_and_full_neighbour_context(case):
    plan = adopt(case, edit(case, create(case)))
    sid = case["segment_ids"][1]
    settings = {
        "service": "gemini",
        "model": "gemini-2.5-flash-tts",
        "performance_enabled": True,
        "tts_context_mode": "both",
    }
    snapshot = {"tts": settings}
    with case["services"]["database"].session() as session:
        freeze_speech_snapshot(session, case["revision_id"], snapshot)
    context = frozen_semantic_contexts(snapshot)
    assert context[sid]["before"] == "The request was rejected."
    assert context[sid]["after"] == "Membership doubled soon afterwards."
    copied = create(case, copy_from_id=plan["id"])
    changed = case["post"](
        "/" + copied["id"],
        {
            "expected_version": copied["version"],
            "unlock_locked": True,
            "items": [
                {
                    "segment_id": sid,
                    "annotation": {
                        "decision": "steer",
                        "delivery": {"instruction": "New direction"},
                    },
                }
            ],
        },
        method="patch",
    )
    assert changed.status_code == 200
    adopt(case, get(case, copied))
    result = segment_performance_settings(
        settings, snapshot, sid, "Yet this defeat would be temporary.", contexts=context
    )
    assert result["_performance"]["delivery"]["instruction"] == "Mark a restrained contrast"
    assert compile_performance("Yet this defeat would be temporary.", result).input.endswith(
        "Transcript:\nYet this defeat would be temporary."
    )
    with pytest.raises(ValueError, match="Spoken text changed"):
        segment_performance_settings(settings, snapshot, sid, "Different text", contexts=context)


def test_effective_audio_identity_is_per_segment_and_changes_with_adoption(case):
    adopt(case, edit(case, create(case)))
    settings = {
        "tts": {
            "service": "audio_cpp",
            "model": "fish_audio_s2_pro_q8_0",
            "performance_enabled": True,
        }
    }
    with case["services"]["database"].session() as session:
        ctx = AudioIdentityContext(session, settings)
        first = ctx.for_segment(plan_blocks.block_by_id(session, case["segment_ids"][0]))
        second = ctx.for_segment(plan_blocks.block_by_id(session, case["segment_ids"][1]))
    assert "performance_request_hash" not in first
    assert "performance_request_hash" in second


def test_preview_returns_compiled_request_without_synthesis(case):
    plan = edit(case, create(case))
    response = case["post"](
        "/" + plan["id"] + "/preview",
        {
            "segment_id": case["segment_ids"][1],
            "service": "audio_cpp",
            "model": "fish_audio_s2_pro_q8_0",
        },
    )
    assert response.status_code == 200, response.get_json()
    result = response.get_json()
    assert result["input"].startswith("[Mark a restrained contrast]")
    assert result["transcript"] == "Yet this defeat would be temporary."


def test_preview_effective_pause_applies_the_chapter_pauses_and_regular_pause(case):
    with case["services"]["database"].session() as session:
        plan_blocks.block_by_id(session, case["segment_ids"][1]).node_kind = "chapter_marker"
        for segment_id in case["segment_ids"]:
            row = plan_blocks.block_by_id(session, segment_id)
            row.silence_after_ms = 700
            # No pause kind, so the stored pause is the regular one, as in the playlist.
            row.speech_plan_json = {}
    plan = create(case)

    def effective(index):
        response = case["post"](
            "/" + plan["id"] + "/preview",
            {
                "segment_id": case["segment_ids"][index],
                "service": "audio_cpp",
                "model": "fish_audio_s2_pro_q8_0",
            },
        )
        assert response.status_code == 200, response.get_json()
        return response.get_json()["assembly_boundary"]["effective_silence_after_ms"]

    # Before a chapter heading, on the heading, and on an ordinary block.
    assert [effective(0), effective(1), effective(2)] == [3000, 1750, 700]


def test_a_direction_over_2200_characters_reaches_the_preview_request(case):
    services = case["services"]
    headers = case["headers"]
    text = "Stay " + "steady " * 400 + "now."
    created_session = case["client"].post(
        "/api/v1/sessions",
        json={"name": "Long direction", "workflow_kind": "audiobook"},
        headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert created_session.status_code == 201, created_session.get_json()
    session_id = created_session.get_json()["id"]
    plan = services["generation"].create_plan(
        session_id, source_revision_id=None, settings={}, segments=[{"text": text, "speaker": "A"}]
    )
    revision = plan["active_revision_id"]
    with services["database"].session() as session:
        segment_id = session.scalars(
            select(m.GenerationSegment.id).where(m.GenerationSegment.plan_revision_id == revision)
        ).one()
    base = f"/api/v1/sessions/{session_id}/performance-plans"
    created = case["client"].post(
        base,
        json={"expected_plan_revision_id": revision, "annotation_format": "pssml"},
        headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert created.status_code == 201, created.get_json()
    # One direction on the whole block: its anchor quotes all of the text.
    direction = {
        "decision": "steer",
        "spans": [{"anchor": {"quote": text}, "delivery": {"emotion": "calm"}}],
    }
    preview = case["client"].post(
        f"{base}/{created.get_json()['id']}/preview",
        json={
            "segment_id": segment_id,
            "service": "audio_cpp",
            "model": "fish_audio_s2_pro_q8_0",
            "annotation": direction,
        },
        headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert preview.status_code == 200, preview.get_json()
    compiled = preview.get_json()
    assert compiled["transcript"] == text
    # The direction reaches the compiled request, or the report says why it does not.
    assert "calm" in compiled["input"] or any(
        "calm" in item["message"] for item in compiled["report"]
    )


def _playlist_pauses(book):
    """The no-run playlist's pause after each block: what assembly would leave."""
    items = book["services"]["generation"].list_segments(
        book["session_id"], fields=["assembly_silence_after_ms"], take_history="selected"
    )["items"]
    return [item["assembly_silence_after_ms"] for item in items]


def _preview_pause(book, plan, index, **extra):
    response = book["post"](
        "/" + plan["id"] + "/preview",
        {"segment_id": book["segment_ids"][index], **extra},
    )
    assert response.status_code == 200, response.get_json()
    return response.get_json()["assembly_boundary"]["effective_silence_after_ms"]


def _set_plan(book, index, plan, silence_after_ms=700):
    with book["services"]["database"].session() as session:
        row = plan_blocks.block_by_id(session, book["segment_ids"][index])
        row.silence_after_ms = silence_after_ms
        row.speech_plan_json = plan


def test_preview_pause_equals_the_playlists_for_a_manual_pause_and_a_pause_kind(case):
    ids = case["segment_ids"]
    with case["services"]["database"].session() as session:
        first = plan_blocks.block_by_id(session, ids[0])
        turn = f'<segment id="{first.id}" boundary_after="dialogue_turn">{first.text}</segment>'
    # A manual pause on a block that ends a dialogue turn, a sentence-kind block, a plain one.
    _set_plan(case, 0, {"speech_xml": turn, "silence_override_ms": 2000}, 2000)
    _set_plan(case, 1, {"pause_kind": "sentence"})
    _set_plan(case, 2, {})
    plan = create(case)
    assert _playlist_pauses(case) == [2000, 250, 700]
    assert [_preview_pause(case, plan, index) for index in range(3)] == [2000, 250, 700]


def _cast_plan(case, **audio):
    from tests.test_playlist_pause_projection import _cast_book, _update_audio

    book = _cast_book(case)
    _update_audio(book, **audio)
    with book["services"]["database"].session() as session:
        plan_id = session.scalar(
            select(m.PerformancePlan.id).where(m.PerformancePlan.status == "adopted")
        )
    return book, {"id": plan_id}


def _pause_edit(book, index, silence_after_ms):
    """A manual pause set as an assistant does, which keeps the adopted plan fitting."""
    block_id = book["segment_ids"][index]
    with book["services"]["database"].session() as session:
        revision = plan_blocks.block_by_id(session, block_id).revision
    response = book["client"].patch(
        f"/api/v1/generation-segments/{block_id}",
        json={"silence_after_ms": silence_after_ms},
        headers={
            **book["headers"],
            "If-Match": f'"{revision}"',
            "Idempotency-Key": str(uuid.uuid4()),
        },
    )
    assert response.status_code == 200, response.get_json()


def test_preview_pause_equals_the_playlists_at_a_voice_change(case):
    book, plan = _cast_plan(case, voice_change_silence_ms=1500)
    # c-one to c-two raises the dialogue-turn pause to the minimum; c-two to c-two keeps it,
    # and the last block has no successor.
    assert _playlist_pauses(book) == [1500, 250, 250]
    assert [_preview_pause(book, plan, index) for index in range(3)] == [1500, 250, 250]
    # A manual pause on the block at the change keeps its own length.
    _pause_edit(book, 0, 400)
    assert _playlist_pauses(book) == [400, 250, 250]
    assert _preview_pause(book, plan, 0) == 400


def test_preview_pause_follows_the_playlists_warn_path_when_the_cast_is_refused(case):
    from tests.test_playlist_pause_projection import _cast_book, _update_audio

    book = _cast_book(
        case,
        cast={
            "characters": {"c-one": {"voice": "one"}, "c-two": {"voice": "two", "service": "xtts"}}
        },
    )
    _update_audio(book, voice_change_silence_ms=1500)
    with book["services"]["database"].session() as session:
        plan = {"id": session.scalar(select(m.PerformancePlan.id))}
    assert _playlist_pauses(book) == [250, 250, 250]
    assert [_preview_pause(book, plan, index) for index in range(3)] == [250, 250, 250]


def test_preview_pause_with_unsaved_markup_keeps_a_manual_pause_and_the_stored_cast_minimum(case):
    book, _adopted = _cast_plan(case, voice_change_silence_ms=1500, paragraph_silence_ms=900)
    plan = create(book, annotation_format="xml")
    first, second = book["segment_ids"][:2]
    paragraph = (
        f'<segment id="{first}" boundary_after="paragraph"><dialogue>'
        '<speaker ref="c-one">Line 0.</speaker></dialogue></segment>'
    )
    unsaved = (
        f'<segment id="{second}" boundary_after="paragraph"><dialogue>'
        '<speaker ref="c-two">Line 1.</speaker></dialogue></segment>'
    )
    # The unsaved boundary is read, and the stored cast's voice change raises it.
    assert _preview_pause(book, plan, 0, speech_xml=paragraph) == 1500
    # Where the paragraph pause is above the minimum, the longer wins.
    assert _preview_pause(book, plan, 1, speech_xml=unsaved) == 900
    # A manual pause is kept as set, over the boundary and the voice change.
    _pause_edit(book, 0, 400)
    plan = create(book, annotation_format="xml")
    assert _preview_pause(book, plan, 0, speech_xml=paragraph) == 400


def test_preview_pause_with_an_unsaved_annotation_uses_the_previewed_boundary(case):
    book, adopted = _cast_plan(case, voice_change_silence_ms=0, paragraph_silence_ms=900)
    first = book["segment_ids"][0]
    # The adopted plan's saved markup ends the block on a dialogue turn: the sentence pause.
    assert _playlist_pauses(book)[0] == 250
    assert _preview_pause(book, adopted, 0) == 250
    response = book["post"](
        "/" + adopted["id"] + "/preview",
        {"segment_id": first, "annotation": {"decision": "none"}},
    )
    assert response.status_code == 200, response.get_json()
    boundary = response.get_json()["assembly_boundary"]
    # An unsaved annotation carries no markup, so no boundary: the block's paragraph
    # pause kind gives the paragraph pause, not the saved markup's.
    assert boundary["boundary_after"] is None, boundary
    assert boundary["effective_silence_after_ms"] == 900, boundary


def test_preview_pause_is_zero_for_a_cue_and_a_non_audiobook_session_as_in_the_playlist(case):
    _set_plan(case, 0, {})
    _set_plan(case, 1, {})
    _set_plan(case, 2, {})
    with case["services"]["database"].session() as session:
        plan_blocks.block_by_id(session, case["segment_ids"][0]).node_kind = "subtitle_cue"
    plan = create(case)
    assert _playlist_pauses(case)[0] == 0
    assert _preview_pause(case, plan, 0) == 0
    assert _preview_pause(case, plan, 1) == _playlist_pauses(case)[1] != 0
    with case["services"]["database"].session() as session:
        session.get(m.SessionRecord, case["session_id"]).workflow_kind = "voiceover"
    assert _playlist_pauses(case) == [0, 0, 0]
    assert [_preview_pause(case, plan, index) for index in range(3)] == [0, 0, 0]


def test_preview_pause_answers_when_the_successors_stored_markup_cannot_be_read(case):
    _set_plan(case, 0, {})
    _set_plan(case, 1, {"speech_xml": "<segment id=", "pause_kind": "paragraph"})
    _set_plan(case, 2, {})
    plan = create(case)
    from pandrator.web.plans.speech_boundaries import freeze_current_boundaries

    with case["services"]["database"].session() as session:
        rows = [plan_blocks.block_by_id(session, sid) for sid in case["segment_ids"][:2]]
        with pytest.raises(ValueError):
            freeze_current_boundaries(session, case["revision_id"], {}, {}, segments=rows)
    # The block's own markup is fine; only its successor's cannot be read.
    assert _preview_pause(case, plan, 0) == 700


def test_preview_pause_of_a_draft_plan_agrees_with_its_own_boundary(case):
    book, _adopted = _cast_plan(case, voice_change_silence_ms=0, paragraph_silence_ms=900)
    first = book["segment_ids"][0]
    # The adopted plan's stored markup ends the block on a dialogue turn: the sentence pause.
    assert _playlist_pauses(book)[0] == 250
    draft = create(book, annotation_format="xml")
    response = book["post"]("/" + draft["id"] + "/preview", {"segment_id": first})
    assert response.status_code == 200, response.get_json()
    boundary = response.get_json()["assembly_boundary"]
    # The draft's boundary differs, and the pause is the one for that boundary.
    assert boundary["boundary_after"] != "dialogue_turn", boundary
    # No boundary: the block's paragraph pause kind gives the paragraph pause.
    assert boundary["effective_silence_after_ms"] == 900, boundary


def test_passive_reanalysis_preserves_locked_entries(case):
    adopted = adopt(case, edit(case, create(case)))
    new = create(case, mode="passive", copy_from_id=adopted["id"])
    assert new["locked_count"] == 1 and new["analysed_count"] == 1
    batch = case["post"]("/" + new["id"] + "/claim").get_json()["batch"]
    assert case["segment_ids"][1] not in [item["segment_id"] for item in batch["items"]]


def test_llm_job_is_queued_not_run_in_request(case):
    with patch("pandrator.logic.llm_handler.chat_completion_with_metadata") as completion:
        plan = create(case, mode="llm", model_name="local/test")
    completion.assert_not_called()
    assert plan["job_id"]
    with case["services"]["database"].session() as session:
        job = session.get(m.Job, plan["job_id"])
        assert job.kind == "speech.performance"
        assert job.payload_json["performance_plan_id"] == plan["id"]


def _llm_response(**kwargs):
    from pandrator.logic.llm_handler import ChatCompletionResult

    request = json.loads(kwargs["messages"][-1]["content"])
    return ChatCompletionResult(
        content=json.dumps(
            {
                "items": [
                    {
                        "segment_id": item["segment_id"],
                        "annotation": {"decision": "none"},
                    }
                    for item in request["items"]
                ]
            }
        ),
        model="local/test",
        usage={"prompt_tokens": 10, "completion_tokens": 5},
    )


def test_llm_runner_checkpoints_and_resumes_without_replaying_completed_work(case):
    from types import SimpleNamespace

    plan = create(case, mode="passive", batch_size=1)
    handlers = case["services"]["workflow_handlers"]
    payload = {"session_id": case["session_id"], "performance_plan_id": plan["id"]}
    calls = []

    def interrupted(**kwargs):
        calls.append(kwargs)
        if len(calls) == 2:
            raise RuntimeError("Simulated model interruption")
        return _llm_response(**kwargs)

    with (
        patch(
            "pandrator.web.providers.provider_settings.build_llm_settings",
            return_value=(SimpleNamespace(provider_configs=[]), "local/test"),
        ),
        patch(
            "pandrator.logic.llm_handler.chat_completion_with_metadata",
            side_effect=interrupted,
        ),
    ):
        with pytest.raises(RuntimeError, match="interruption"):
            plans.run_analysis(handlers, payload, lambda *args: None, threading.Event())
    state = get(case, plan)
    assert state["analysed_count"] == 1
    assert [batch["status"] for batch in state["batches"]] == [
        "completed",
        "pending",
        "pending",
    ]
    with (
        patch(
            "pandrator.web.providers.provider_settings.build_llm_settings",
            return_value=(SimpleNamespace(provider_configs=[]), "local/test"),
        ),
        patch(
            "pandrator.logic.llm_handler.chat_completion_with_metadata",
            side_effect=_llm_response,
        ) as resumed,
    ):
        result = plans.run_analysis(handlers, payload, lambda *args: None, threading.Event())
    assert result["status"] == "ready_for_review"
    assert resumed.call_count == 2
    assert get(case, plan)["status"] == "draft"
    with case["services"]["database"].session() as session:
        events = list(
            session.scalars(
                select(m.UsageEvent).where(m.UsageEvent.session_id == case["session_id"])
            )
        )
        assert len(events) == 3
        assert all(event.model_id == "local/test" for event in events)


def test_cancelled_performance_job_ends_cancelled_through_the_queue(case):
    from types import SimpleNamespace

    from pandrator.logic.llm_handler import ChatCompletionResult
    from pandrator.web.jobs.jobs import Worker

    plan = create(case, mode="llm", model_name="local/test")
    job_id = plan["job_id"]
    services = case["services"]
    partial = ChatCompletionResult(
        model="local/test",
        usage={"prompt_tokens": 3, "provider_response_count": 1},
        cost=0.02,
        cost_source="fixture",
    )

    def canceled(**_kwargs):
        services["jobs"].request_cancel(job_id)
        cancel_event = _kwargs.get("cancel_event")
        assert cancel_event is not None and cancel_event.wait(5)
        error = InterruptedError("The language model request was cancelled.")
        error.result = partial  # type: ignore[attr-defined]
        raise error

    with (
        patch(
            "pandrator.web.providers.provider_settings.build_llm_settings",
            return_value=(SimpleNamespace(provider_configs=[]), "local/test"),
        ),
        patch(
            "pandrator.logic.llm_handler.chat_completion_with_metadata",
            side_effect=canceled,
        ),
    ):
        assert Worker(
            services["jobs"],
            "performance-worker",
            services["workflow_handlers"].handlers(),
        ).run_once()
    assert services["jobs"].get(job_id).status == "canceled"
    with services["database"].session() as session:
        events = list(
            session.scalars(
                select(m.UsageEvent).where(m.UsageEvent.session_id == case["session_id"])
            )
        )
        assert len(events) == 1
        assert events[0].stage == "performance_planning"
        assert events[0].input_tokens == 3
        assert events[0].cost_usd == pytest.approx(0.02)


def test_failed_model_request_keeps_its_spent_usage(case):
    from types import SimpleNamespace

    from pandrator.logic.llm_handler import ChatCompletionResult, LLMRequestError

    plan = create(case, mode="passive", batch_size=1)
    handlers = case["services"]["workflow_handlers"]
    payload = {"session_id": case["session_id"], "performance_plan_id": plan["id"]}
    partial = ChatCompletionResult(
        model="local/test",
        usage={
            "prompt_tokens": 11,
            "completion_tokens": 3,
            "provider_response_count": 1,
        },
        cost=0.03,
        cost_source="fixture",
    )

    def refused(**_kwargs):
        raise LLMRequestError(
            "The provider refused the request.",
            status_code=401,
            result=partial,
        )

    with (
        patch(
            "pandrator.web.providers.provider_settings.build_llm_settings",
            return_value=(SimpleNamespace(provider_configs=[]), "local/test"),
        ),
        patch(
            "pandrator.logic.llm_handler.chat_completion_with_metadata",
            side_effect=refused,
        ),
        pytest.raises(LLMRequestError),
    ):
        plans.run_analysis(handlers, payload, lambda *args: None, threading.Event())

    with case["services"]["database"].session() as session:
        events = list(
            session.scalars(
                select(m.UsageEvent).where(m.UsageEvent.session_id == case["session_id"])
            )
        )
        assert len(events) == 1
        assert events[0].stage == "performance_planning"
        assert events[0].input_tokens == 11 and events[0].output_tokens == 3
        assert events[0].cost_usd == pytest.approx(0.03)
        assert events[0].raw_usage_json["response_count"] == 1


def test_missing_performance_is_inspectable_but_generation_still_rejects_it(case):
    snapshot = {
        "tts": {
            "service": "audio_cpp",
            "model": "fish_audio_s2_pro_q8_0",
            "performance_enabled": True,
        }
    }
    with case["services"]["database"].session() as session:
        identity = AudioIdentityContext(session, snapshot).for_segment(
            plan_blocks.block_by_id(session, case["segment_ids"][0])
        )
        assert identity["performance_request_hash"] == "unavailable"
        with pytest.raises(ValueError, match="no adopted performance"):
            freeze_speech_snapshot(session, case["revision_id"], snapshot)


@pytest.mark.parametrize("batch_size", [1, 2])
def test_real_generation_runner_applies_frozen_performance_to_each_short_request(case, batch_size):
    from pydub import AudioSegment

    from pandrator.web.providers.tts_providers import TtsBatchResult, TtsCapabilities
    from pandrator.web.voices.pronunciations import PronunciationLibrary

    adopt(case, edit(case, create(case)))
    # The performance directs the words it was adopted for: a respelling waits.
    PronunciationLibrary(case["services"]["database"]).create(
        {"source_form": "defeat", "phonetic": "dih-feet", "language": "und", "status": "reviewed"}
    )
    service = case["services"]["generation"]
    handlers = case["services"]["workflow_handlers"]
    started = service.start(
        case["session_id"],
        speech_plan_revision_id=case["revision_id"],
        run_override={
            "tts": {
                "service": "gemini",
                "model": "gemini-2.5-flash-tts",
                "voice": "Kore",
                "generation_prompt": "Restrained narration",
                "tts_context_mode": "both",
                "tts_batch_size": batch_size,
                "tts_concurrent_requests": 1,
            }
        },
    )
    requests = []
    batch_calls = []

    def synthesize(text, settings, **_options):
        requests.append(compile_performance(text, settings))
        return AudioSegment.silent(duration=20)

    def synthesize_batch(items, **_options):
        batch_calls.append(len(items))
        for item in items:
            yield TtsBatchResult(id=item.id, audio=synthesize(item.text, item.settings))

    capabilities = TtsCapabilities(
        batch_synthesis=batch_size > 1,
        streaming_batch=batch_size > 1,
        max_batch_size=batch_size,
    )
    with (
        patch.object(handlers.tts_providers, "synthesize", side_effect=synthesize),
        patch.object(handlers.tts_providers, "synthesize_batch", side_effect=synthesize_batch),
        patch.object(handlers.tts_providers, "synthesis_capabilities", return_value=capabilities),
        patch.object(
            handlers,
            "_optimize_generation_texts",
            side_effect=AssertionError("Frozen speech must not be rewritten"),
        ),
    ):
        handlers.run_generation(
            {"generation_run_id": started["id"]}, lambda *args: None, threading.Event()
        )
    assert len(requests) == 3
    middle = next(
        request
        for request in requests
        if request.transcript == "Yet this defeat would be temporary."
    )
    assert middle.input.endswith("Transcript:\nYet this defeat would be temporary.")
    assert "The request was rejected." in middle.input
    assert "Membership doubled soon afterwards." in middle.input
    assert "Mark a restrained contrast" in middle.input
    assert all(request.input.count("Transcript:\n") == 1 for request in requests)
    assert bool(batch_calls) == (batch_size > 1)


def test_directed_generation_does_not_silently_regroup_blocks():
    from pandrator.logic.dubbing.passage_regroup import select_second_pass

    args = dict(operation="generate", has_selected_ids=False, workflow_kind="voiceover")
    baseline = {
        "speech_block_generation_mode": "passage",
        "speech_block_regroup_enabled": True,
    }
    assert select_second_pass({"tts": baseline}, **args) == "regroup"
    assert select_second_pass({"tts": {**baseline, "performance_enabled": True}}, **args) is None
    assert select_second_pass({"tts": {**baseline, "tts_context_mode": "both"}}, **args) is None


@pytest.mark.parametrize("action", ["claim", "renew", "adopt"])
def test_missing_lease_expiry_is_invalid_and_recoverable(case, action):
    plan = create(case, mode="passive")
    claim = case["post"]("/" + plan["id"] + "/claim").get_json()
    if action == "adopt":
        active = case["post"](
            "/" + plan["id"] + "/adopt",
            {"expected_version": plan["version"], "accept_unanalysed": True},
        )
        assert active.status_code == 409
    with case["services"]["database"].session() as session:
        batch = session.get(m.PerformanceBatch, claim["batch_id"])
        batch.lease_expires_at = None
    items = [{"segment_id": key, "annotation": {"decision": "none"}} for key in case["segment_ids"]]
    old_path = f"/{plan['id']}/batches/{claim['batch_id']}"
    assert (
        case["post"](
            old_path + "/submit", {"lease_token": claim["lease_token"], "items": items}
        ).status_code
        == 409
    )
    if action == "claim":
        recovered = case["post"]("/" + plan["id"] + "/claim")
        assert recovered.status_code == 200, recovered.get_json()
        new = recovered.get_json()
        assert new["batch_id"] == claim["batch_id"]
        assert new["lease_token"] != claim["lease_token"]
        assert new["lease_expires_at"]
        assert (
            case["post"](old_path + "/renew", {"lease_token": claim["lease_token"]}).status_code
            == 409
        )
        assert (
            case["post"](
                old_path + "/submit", {"lease_token": claim["lease_token"], "items": items}
            ).status_code
            == 409
        )
    elif action == "renew":
        refused = case["post"](old_path + "/renew", {"lease_token": claim["lease_token"]})
        assert refused.status_code == 409, refused.get_json()
        with case["services"]["database"].session() as session:
            batch = session.get(m.PerformanceBatch, claim["batch_id"])
            assert batch.status == "leased"
            assert batch.lease_token == claim["lease_token"]
            assert batch.lease_expires_at is None
    else:
        adopted = case["post"](
            "/" + plan["id"] + "/adopt",
            {"expected_version": plan["version"], "accept_unanalysed": True},
        )
        assert adopted.status_code == 200, adopted.get_json()
        assert get(case, plan)["status"] == "adopted"


@pytest.mark.parametrize("failure_batch", [1, 2])
def test_usage_initialization_failure_preserves_error_and_releases_lease(case, failure_batch):
    from types import SimpleNamespace

    from pandrator.web.providers.tts_optimization import OptimizationUsage

    plan = create(case, mode="passive", batch_size=1)
    handlers = case["services"]["workflow_handlers"]
    payload = {"session_id": case["session_id"], "performance_plan_id": plan["id"]}
    allocations = [OptimizationUsage() for _ in range(failure_batch - 1)]
    allocations.append(RuntimeError("Usage initialization failed"))
    with (
        patch(
            "pandrator.web.providers.provider_settings.build_llm_settings",
            return_value=(SimpleNamespace(provider_configs=[]), "local/test"),
        ),
        patch(
            "pandrator.web.providers.tts_optimization.OptimizationUsage", side_effect=allocations
        ),
        patch(
            "pandrator.logic.llm_handler.chat_completion_with_metadata",
            side_effect=_llm_response,
        ) as provider,
        patch.object(handlers.usage, "record", wraps=handlers.usage.record) as accounting,
    ):
        with pytest.raises(RuntimeError, match="^Usage initialization failed$"):
            plans.run_analysis(handlers, payload, lambda *args: None, threading.Event())
    assert provider.call_count == accounting.call_count == failure_batch - 1
    state = get(case, plan)
    assert state["analysed_count"] == failure_batch - 1
    assert [batch["status"] for batch in state["batches"]] == (
        ["completed"] * (failure_batch - 1) + ["pending"] * (4 - failure_batch)
    )
    with case["services"]["database"].session() as session:
        events = list(
            session.scalars(
                select(m.UsageEvent).where(m.UsageEvent.session_id == case["session_id"])
            )
        )
        assert len(events) == failure_batch - 1
        for batch in session.scalars(
            select(m.PerformanceBatch).where(
                m.PerformanceBatch.performance_plan_id == plan["id"],
                m.PerformanceBatch.status == "pending",
            )
        ):
            assert batch.lease_token is None and batch.lease_expires_at is None


def test_an_analysis_job_that_was_taken_over_gives_back_nothing(case):
    from types import SimpleNamespace

    from pandrator.web.db.job_execution import current_job_lease
    from pandrator.web.jobs.job_lease_fence import JobLeaseLost

    plan = create(case, mode="passive", batch_size=1)
    handlers = case["services"]["workflow_handlers"]
    database = case["services"]["database"]
    payload = {"session_id": case["session_id"], "performance_plan_id": plan["id"]}
    handlers.jobs.enqueue("performance.analyse", payload, session_id=case["session_id"])
    claimed = handlers.jobs.claim("old-worker")
    with database.immediate_session() as session:
        job = session.get(m.Job, claimed.id)
        job.lease_owner = "successor"
        job.lease_generation = claimed.lease_generation + 1
        # The successor has taken a batch of the plan.
        batch = session.scalar(
            select(m.PerformanceBatch)
            .where(m.PerformanceBatch.performance_plan_id == plan["id"])
            .order_by(m.PerformanceBatch.ordinal)
        )
        batch.status, batch.lease_token = "leased", "successor-token"
        batch.usage_json = {"analysis_lease": "successor-token"}
        batch_id = batch.id

    token = current_job_lease.set(
        {
            "job_id": claimed.id,
            "owner_id": "old-worker",
            "lease_generation": claimed.lease_generation,
        }
    )
    try:
        with (
            patch(
                "pandrator.web.providers.provider_settings.build_llm_settings",
                return_value=(SimpleNamespace(provider_configs=[]), "local/test"),
            ),
            pytest.raises(JobLeaseLost),
        ):
            plans.run_analysis(handlers, payload, lambda *args: None, threading.Event())
    finally:
        current_job_lease.reset(token)
    with database.session() as session:
        batch = session.get(m.PerformanceBatch, batch_id)
        assert (batch.status, batch.lease_token) == ("leased", "successor-token")


@pytest.mark.parametrize("replacement_lease", [False, True])
def test_progress_failure_releases_only_its_owned_analysis_lease(case, replacement_lease):
    from types import SimpleNamespace

    plan = create(case, mode="passive", batch_size=1)
    handlers = case["services"]["workflow_handlers"]
    payload = {"session_id": case["session_id"], "performance_plan_id": plan["id"]}

    def fail_progress(*args):
        if replacement_lease:
            with case["services"]["database"].immediate_session() as session:
                batch = session.scalar(
                    select(m.PerformanceBatch).where(
                        m.PerformanceBatch.performance_plan_id == plan["id"],
                        m.PerformanceBatch.status == "leased",
                    )
                )
                batch.lease_token = "replacement-token"
        raise RuntimeError("Progress update failed")

    with (
        patch(
            "pandrator.web.providers.provider_settings.build_llm_settings",
            return_value=(SimpleNamespace(provider_configs=[]), "local/test"),
        ),
        patch("pandrator.logic.llm_handler.chat_completion_with_metadata") as provider,
        patch.object(handlers.usage, "record") as accounting,
    ):
        with pytest.raises(RuntimeError, match="^Progress update failed$"):
            plans.run_analysis(handlers, payload, fail_progress, threading.Event())
    provider.assert_not_called()
    accounting.assert_not_called()
    state = get(case, plan)
    assert state["analysed_count"] == 0
    assert [batch["status"] for batch in state["batches"]] == (
        ["leased", "pending", "pending"] if replacement_lease else ["pending"] * 3
    )
    with case["services"]["database"].session() as session:
        first = session.scalar(
            select(m.PerformanceBatch)
            .where(m.PerformanceBatch.performance_plan_id == plan["id"])
            .order_by(m.PerformanceBatch.ordinal)
        )
        if replacement_lease:
            assert first.lease_token == "replacement-token"
            assert first.lease_expires_at is not None
        else:
            assert first.lease_token is None and first.lease_expires_at is None


def _adopted(case, *, locked=True, **options):
    """An adopted plan whose middle block holds the one explicit choice."""
    plan = create(case, context_before=1, context_after=0, **options)
    return adopt(case, edit(case, plan, index=1, locked=locked))


def _change(case, index, **values):
    with case["services"]["database"].session() as session:
        segment = plan_blocks.block_by_id(session, case["segment_ids"][index])
        for key, value in values.items():
            setattr(segment, key, value)


def _items(plan):
    return {item["id"]: item for item in plan["items"]}


def _drop_carried_plan(case, revision_id):
    """Leave the revision as one written before plans followed the blocks."""
    with case["services"]["database"].session() as session:
        for plan in session.scalars(
            select(m.PerformancePlan).where(m.PerformancePlan.plan_revision_id == revision_id)
        ):
            session.delete(plan)


@pytest.mark.parametrize("locked", [True, False])
def test_copy_of_stale_plan_keeps_entries_whose_block_and_context_are_unchanged(case, locked):
    adopted = _adopted(case, locked=locked)
    _change(case, 0, text="The request was rejected outright.")
    assert get(case, adopted)["stale"]
    copied = create(case, copy_from_id=adopted["id"])
    first, middle, last = case["segment_ids"]
    items = _items(copied)
    # The edited block is unreviewed again.
    assert items[first]["annotation"] is None
    # Its neighbour was planned with it as context: only a locked choice stays.
    if locked:
        assert (
            items[middle]["annotation"]["delivery"]["instruction"] == "Mark a restrained contrast"
        )
    else:
        assert items[middle]["annotation"] is None
    # The last block and its context are unchanged.
    assert items[last]["annotation"] is not None
    expected = (2, 1) if locked else (1, 2)
    assert (copied["copied_count"], copied["skipped_count"]) == expected
    assert copied["copied_from_id"] == adopted["id"]


def test_copy_of_stale_plan_notices_a_block_change_beyond_its_text(case):
    adopted = _adopted(case)
    _change(case, 2, silence_after_ms=900)
    copied = create(case, copy_from_id=adopted["id"])
    assert _items(copied)[case["segment_ids"][2]]["annotation"] is None
    assert (copied["copied_count"], copied["skipped_count"]) == (2, 1)


def test_copy_of_stale_plan_made_before_block_hashes_compares_recorded_fields(case):
    adopted = _adopted(case)
    with case["services"]["database"].session() as session:
        plan = session.get(m.PerformancePlan, adopted["id"])
        units = performance_entries.unit_map(session, plan)
        performance_entries.set_units(
            session,
            plan,
            [
                {key: value for key, value in unit.items() if key != "source_hash"}
                for unit in units.values()
            ],
        )
    _change(case, 0, text="The request was rejected outright.")
    copied = create(case, copy_from_id=adopted["id"])
    assert (copied["copied_count"], copied["skipped_count"]) == (2, 1)


def test_reanalysis_copy_can_keep_unchanged_entries(case):
    adopted = _adopted(case, locked=False)
    _change(case, 0, text="The request was rejected outright.")
    reconsidered = create(case, mode="passive", copy_from_id=adopted["id"])
    assert reconsidered["copied_count"] == 0
    assert sum(batch["unit_count"] for batch in reconsidered["batches"]) == 3
    kept = create(case, mode="passive", copy_from_id=adopted["id"], keep_unchanged=True)
    assert kept["copied_count"] == 1
    assert sum(batch["unit_count"] for batch in kept["batches"]) == 2
    refused = case["post"](
        "", {"expected_plan_revision_id": case["revision_id"], "keep_unchanged": True}
    )
    assert refused.status_code == 422


@pytest.mark.parametrize("annotation_format", ["pssml", "xml"])
def test_restore_carries_the_adopted_plan_without_a_new_review(case, annotation_format):
    if annotation_format == "xml":
        adopted = adopt(case, create(case, annotation_format="xml"))
    else:
        adopted = _adopted(case)
    result = case["services"]["generation"].revise_topology(
        case["session_id"],
        case["revision_id"],
        {"action": "restore", "target_revision_id": case["revision_id"], "reason": "edit_copy"},
    )
    assert result["review_required"]["performance"] is False
    carried = get(case, {"id": result["carried_performance_plan_id"]})
    assert carried["status"] == "adopted" and not carried["stale"]
    assert carried["carried_from_id"] == adopted["id"]
    assert carried["plan_revision_id"] == result["plan_revision_id"]
    assert [item["id"] for item in carried["items"]] == result["segment_ids"]
    if annotation_format == "xml":
        for item in carried["items"]:
            assert f'id="{item["id"]}"' in item["speech_xml"]
    else:
        assert (
            carried["items"][1]["annotation"]["delivery"]["instruction"]
            == "Mark a restrained contrast"
        )
    snapshot = {"tts": {"performance_enabled": True}}
    with case["services"]["database"].session() as session:
        plans.freeze_performance_snapshot(session, result["plan_revision_id"], snapshot)
    assert snapshot["performance_snapshot"]["id"] == carried["id"]
    for item in carried["items"]:
        # The carried markup validates against its new block at synthesis.
        markup = plans.speech_markup_for_segment(snapshot, item["id"], item["spoken_text"])
        assert (markup is not None) == (annotation_format == "xml")


def test_a_stored_performance_snapshot_can_be_narrowed_after_its_pause_map(case):
    """A run of some blocks cuts the annotations it stores and names them."""
    from copy import deepcopy

    from pandrator.web.plans.generation_performance_snapshot import (
        freeze_generation_performance_snapshot,
    )

    _adopted(case)
    snapshot: dict = {"tts": {"performance_enabled": True}}
    with case["services"]["database"].session() as session:
        freeze_generation_performance_snapshot(session, case["revision_id"], snapshot)
    frozen = snapshot["performance_snapshot"]
    assert set(frozen["annotations"]) == set(case["segment_ids"])
    assert "scope" not in frozen
    before = deepcopy(frozen)
    kept = [case["segment_ids"][1], case["segment_ids"][0], case["segment_ids"][1]]
    plans.narrow_performance_snapshot(snapshot, kept)
    assert frozen["scope"] == sorted(set(kept))
    assert set(frozen["annotations"]) == set(kept)
    assert frozen["annotations"][kept[0]] == before["annotations"][kept[0]]
    narrowed = {"annotations", "scope"}
    assert {key: value for key, value in frozen.items() if key not in narrowed} == {
        key: value for key, value in before.items() if key not in narrowed
    }
    # A snapshot without one changes nothing, and neither does a second cut.
    empty: dict = {"tts": {"performance_enabled": True}}
    plans.narrow_performance_snapshot(empty, kept)
    assert "performance_snapshot" not in empty
    plans.narrow_performance_snapshot(snapshot, [case["segment_ids"][0]])
    assert frozen["scope"] == [case["segment_ids"][0]]
    assert set(frozen["annotations"]) == {case["segment_ids"][0]}

    # One freeze cannot narrow the cast alone and every per-block map at once.
    snapshot = {"tts": {"performance_enabled": True}}
    with (
        case["services"]["database"].session() as session,
        pytest.raises(ValueError, match="narrow the cast alone"),
    ):
        freeze_generation_performance_snapshot(
            session,
            case["revision_id"],
            snapshot,
            _freeze_segment_ids=[case["segment_ids"][0]],
            _cast_freeze_segment_ids=[case["segment_ids"][0]],
        )


def test_restore_of_a_current_plan_with_units_made_before_structure_fields_needs_no_review(case):
    # Judged per block, such units would all need review; a plan that fits its
    # revision as a whole is not judged, so the restore needs none.
    adopted = _adopted(case)
    with case["services"]["database"].session() as session:
        plan = session.get(m.PerformancePlan, adopted["id"])
        units = performance_entries.unit_map(session, plan)
        performance_entries.set_units(
            session,
            plan,
            [
                {
                    key: value
                    for key, value in unit.items()
                    if key not in {"speaker", "language", "node_kind", "section_id"}
                }
                for unit in units.values()
            ],
        )
    assert not get(case, adopted)["stale"]
    result = case["services"]["generation"].revise_topology(
        case["session_id"],
        case["revision_id"],
        {"action": "restore", "target_revision_id": case["revision_id"]},
    )
    assert result["review_required"]["performance"] is False
    carried = get(case, {"id": result["carried_performance_plan_id"]})
    assert not carried["stale"] and carried["review_segment_count"] == 0


def test_a_topology_batch_carries_the_plan_and_reviews_only_the_new_blocks(case):
    # A batch carries the adopted plan through its splits and merges as a
    # single edit does. A legacy direction does not follow a split block, so
    # exactly the blocks the batch created need a new review.
    adopted = _adopted(case)
    revision = case["revision_id"]
    response = case["client"].post(
        f"/api/v1/sessions/{case['session_id']}/generation-plan/topology/batch",
        json={
            "expected_revision_id": revision,
            "operations": [{"action": "split", "segment_id": case["segment_ids"][0], "cursor": 3}],
        },
        headers={
            **case["headers"],
            "If-Match": f'"{revision}"',
            "Idempotency-Key": str(uuid.uuid4()),
        },
    )
    assert response.status_code == 201, response.get_json()
    result = response.get_json()
    assert result["plan_revision_id"] != revision
    assert result["review_required"]["performance"] is True
    carried = get(case, {"id": result["carried_performance_plan_id"]})
    assert carried["status"] == "adopted" and carried["stale"]
    assert carried["carried_from_id"] == adopted["id"]
    assert carried["plan_revision_id"] == result["plan_revision_id"]
    assert list(result["changed_entries"]) == case["segment_ids"][:1]
    halves = result["changed_entries"][case["segment_ids"][0]]
    source, items = _items(adopted), _items(carried)
    assert carried["review_segment_count"] == 2
    assert {segment["id"] for segment in carried["review_segments"]} == set(halves)
    for kept in case["segment_ids"][1:]:
        assert items[kept]["annotation"] == source[kept]["annotation"]


@pytest.mark.parametrize("change", ["fits", "structure", "removed"])
def test_restore_of_a_stale_plan_carries_it_judged_per_block(case, change):
    # Upstream carried nothing from a plan made stale by an edit, so from the
    # second edit copy on the plan was lost. Each entry now moves with its
    # block and is judged on the new revision as it was on the source.
    adopted = _adopted(case)
    _change(case, 0, text="The request was rejected outright.")
    if change == "structure":
        _change(case, 2, speaker="B")
    elif change == "removed":
        _change(case, 2, removed=True)
    source = get(case, adopted)
    assert source["stale"]
    result = case["services"]["generation"].revise_topology(
        case["session_id"],
        case["revision_id"],
        {"action": "restore", "target_revision_id": case["revision_id"]},
    )
    lineage = {key: children[0] for key, children in result["lineage"].items()}
    assert result["review_required"]["performance"] is (change == "structure")
    carried = get(case, {"id": result["carried_performance_plan_id"]})
    assert carried["status"] == "adopted" and carried["stale"]
    assert carried["carried_from_id"] == adopted["id"]
    # Every entry is mapped, a removed block's included.
    assert [item["id"] for item in carried["items"]] == result["segment_ids"]
    assert (carried["changed_segment_count"], carried["review_segment_count"]) == (
        source["changed_segment_count"],
        source["review_segment_count"],
    )
    assert carried["review_segments"] == [
        {"ordinal": item["ordinal"], "id": lineage[item["id"]]}
        for item in source["review_segments"]
    ]
    snapshot: dict = {}
    with case["services"]["database"].session() as session:
        plans.freeze_performance_snapshot(session, result["plan_revision_id"], snapshot)
    frozen = snapshot["performance_snapshot"]
    first, middle, last = (lineage[key] for key in case["segment_ids"])
    assert frozen["id"] == carried["id"]
    # The unchanged middle entry freezes as it was; the edited block fits.
    assert (
        frozen["annotations"][middle]["annotation"]["delivery"]["instruction"]
        == "Mark a restrained contrast"
    )
    assert first in frozen["annotations"]
    assert (last in frozen["annotations"]) is (change == "fits")
    assert frozen["review_segment_ids"] == ([last] if change == "structure" else [])


@pytest.mark.parametrize("locked", [True, False])
def test_a_copy_of_a_plan_carried_stale_keeps_what_a_copy_of_its_source_keeps(case, locked):
    # The carried plan keeps the edited block's old hash and moves the others,
    # so copying it judges the restored blocks exactly as copying the source.
    adopted = _adopted(case, locked=locked)
    _change(case, 0, text="The request was rejected outright.")
    result = case["services"]["generation"].revise_topology(
        case["session_id"],
        case["revision_id"],
        {"action": "restore", "target_revision_id": case["revision_id"]},
    )
    carried_id = result["carried_performance_plan_id"]
    carried = get(case, {"id": carried_id})
    assert carried["stale"] and carried["carried_from_id"] == adopted["id"]
    copied = create(
        {**case, "revision_id": result["plan_revision_id"]},
        copy_from_id=carried_id,
        keep_unchanged=True,
    )
    first, middle, last = result["segment_ids"]
    items = _items(copied)
    assert items[first]["annotation"] is None
    if locked:
        assert (
            items[middle]["annotation"]["delivery"]["instruction"] == "Mark a restrained contrast"
        )
    else:
        assert items[middle]["annotation"] is None
    assert items[last]["annotation"] is not None
    expected = (2, 1) if locked else (1, 2)
    assert (copied["copied_count"], copied["skipped_count"]) == expected
    assert copied["copied_from_id"] == carried_id


def _adopted_xml(case):
    """An adopted XML plan: a locked delivery on the first block, an event in
    the second, and an unlocked delivery on the last."""
    plan = create(case, annotation_format="xml")
    first, middle, last = case["segment_ids"]
    items = [
        {
            "segment_id": first,
            "speech_xml": f'<segment id="{first}"><em>cross</em>The request was rejected.</segment>',
            "locked": True,
        },
        {
            "segment_id": middle,
            "speech_xml": (
                f'<segment id="{middle}">Yet this defeat<event kind="laugh"/>'
                " would be temporary.</segment>"
            ),
            "locked": True,
        },
        {
            "segment_id": last,
            "speech_xml": f'<segment id="{last}"><em>calm</em>Membership doubled soon afterwards.</segment>',
        },
    ]
    edited = case["post"](
        "/" + plan["id"],
        {"expected_version": plan["version"], "items": items},
        method="patch",
    )
    assert edited.status_code == 200, edited.get_json()
    return adopt(case, get(case, plan))


@pytest.mark.parametrize("mode", ["manual", "passive", "llm"])
def test_a_new_draft_starts_from_a_stale_adopted_plans_valid_entries(case, mode):
    adopted = _adopted_xml(case)
    first, middle, last = case["segment_ids"]
    # A fitted edit inside the first block's text, and one that crosses the
    # event in the second.
    _change(case, 0, text="The request was firmly rejected.")
    _change(case, 1, text="Temporary.")
    read = get(case, adopted)
    assert (read["changed_segment_count"], read["review_segment_count"]) == (2, 1)
    options = {"model_name": "local/test"} if mode == "llm" else {}
    # An llm draft only queues its analysis job, which is never run here.
    with patch("pandrator.logic.llm_handler.chat_completion_with_metadata") as completion:
        draft = create(case, annotation_format="xml", mode=mode, **options)
    completion.assert_not_called()
    assert bool(draft.get("job_id")) is (mode == "llm")
    assert "copied_from_id" not in draft
    items = _items(draft)
    # The fitted entry is rebased onto the new text, the review block starts
    # from its own markup, and the unchanged block keeps its entry.
    assert items[first]["speech_xml"] == (
        f'<segment id="{first}"><em>cross</em>The request was firmly rejected.</segment>'
    )
    assert "<event" not in items[middle]["speech_xml"]
    assert "<em>calm</em>" in items[last]["speech_xml"]
    if mode == "manual":
        # A manual draft starts from those entries but records no choice.
        assert all(item["annotation"] is None for item in items.values())
    else:
        # Reanalysis (passive or llm) keeps only the locked entry that still holds.
        assert [key for key, item in items.items() if item["annotation"]] == [first]
        assert sum(batch["unit_count"] for batch in draft["batches"]) == 2


def _speaker_plan(case, *, locked=()):
    """An adopted plan that says who speaks every block."""
    plan = create(case, annotation_format="xml", purpose="speakers")
    edited = case["post"](
        "/" + plan["id"],
        {
            "expected_version": plan["version"],
            "items": [
                {
                    "segment_id": item["id"],
                    "speech_xml": (
                        f'<segment id="{item["id"]}"><dialogue><speaker g="female">'
                        f"{item['spoken_text']}</speaker></dialogue></segment>"
                    ),
                    "locked": index in locked,
                    "reason": "Checked by hand" if index in locked else "",
                }
                for index, item in enumerate(plan["items"])
            ],
        },
        method="patch",
    )
    assert edited.status_code == 200, edited.get_json()
    return adopt(case, get(case, plan))


def _frozen_voices(case):
    snapshot = {}
    with case["services"]["database"].session() as session:
        plans.freeze_performance_snapshot(session, case["revision_id"], snapshot)
    return [
        "female" in (record_markup(entry["annotation"]) or "")
        for entry in snapshot["performance_snapshot"]["annotations"].values()
    ]


def test_delivery_directions_over_a_speaker_plan_keep_the_speakers(case):
    """What an assistant does: the tool's defaults, claimed, submitted, adopted."""
    _speaker_plan(case)
    asked = CreatePerformancePlanInput(
        session_id=case["session_id"],
        expected_plan_revision_id=case["revision_id"],
        idempotency_key="delivery-directions",
    ).model_dump(
        mode="json",
        exclude={"session_id", "include_units", "idempotency_key"},
        exclude_none=True,
    )
    created = case["post"]("", asked)
    assert created.status_code == 201, created.get_json()
    draft = created.get_json()
    claim = case["post"]("/" + draft["id"] + "/claim").get_json()
    submitted = case["post"](
        f"/{draft['id']}/batches/{claim['batch_id']}/submit",
        {
            "lease_token": claim["lease_token"],
            "items": [
                {
                    "segment_id": item["segment_id"],
                    "speech_xml": item["speech_xml"].replace(
                        '<speaker g="female">', '<speaker g="female"><em>calm</em>'
                    ),
                }
                for item in claim["batch"]["items"]
            ],
        },
    )
    assert submitted.status_code == 200, submitted.get_json()
    after = adopt(case, get(case, draft))
    assert all("<em>calm</em>" in item["speech_xml"] for item in after["items"])
    assert _frozen_voices(case) == [True, True, True]


def test_the_api_adds_directions_as_markup_unless_asked_otherwise(case):
    created = case["post"]("", {"expected_plan_revision_id": case["revision_id"]})
    assert created.status_code == 201, created.get_json()
    assert created.get_json()["settings"]["annotation_format"] == "xml"


def test_a_pssml_draft_over_a_speaker_plan_is_refused(case):
    _speaker_plan(case)
    for mode in ("manual", "passive"):
        refused = case["post"](
            "",
            {
                "expected_plan_revision_id": case["revision_id"],
                "mode": mode,
                "annotation_format": "pssml",
            },
        )
        assert refused.status_code == 422
        assert "annotation_format=xml" in str(refused.get_json())


def test_a_pssml_draft_made_before_is_refused_at_adoption(case):
    _speaker_plan(case)
    with patch.object(plans, "_refuse_dropped_speakers"):
        draft = create(case, mode="passive")
    claim = case["post"]("/" + draft["id"] + "/claim").get_json()
    submitted = case["post"](
        f"/{draft['id']}/batches/{claim['batch_id']}/submit",
        {
            "lease_token": claim["lease_token"],
            "items": [
                {"segment_id": item["segment_id"], "annotation": {"decision": "none"}}
                for item in claim["batch"]["items"]
            ],
        },
    )
    assert submitted.status_code == 200, submitted.get_json()
    draft = get(case, draft)
    refused = case["post"](
        "/" + draft["id"] + "/adopt",
        {"expected_version": draft["version"], "accept_unanalysed": True},
    )
    assert refused.status_code == 422
    assert "annotation_format=xml" in str(refused.get_json())
    assert _frozen_voices(case) == [True, True, True]


def test_an_adopted_manual_draft_keeps_the_protected_blocks(case):
    _speaker_plan(case, locked=(0, 2))
    draft = create(case, annotation_format="xml", mode="manual", purpose="combined")
    assert draft["locked_count"] == 0
    middle = case["segment_ids"][1]
    edited = case["post"](
        "/" + draft["id"],
        {
            "expected_version": draft["version"],
            "items": [
                {
                    "segment_id": middle,
                    "speech_xml": (
                        f'<segment id="{middle}">Yet this defeat would be temporary.</segment>'
                    ),
                }
            ],
        },
        method="patch",
    )
    assert edited.status_code == 200, edited.get_json()
    after = adopt(case, get(case, draft))
    assert [item["annotation"]["locked"] for item in after["items"]] == [
        True,
        False,
        True,
    ]
    assert after["items"][0]["annotation"]["reason"] == "Checked by hand"
    assert _frozen_voices(case) == [True, False, True]


@pytest.mark.parametrize("annotation_format", ["pssml", "xml"])
def test_an_adopted_manual_draft_keeps_the_directions_of_a_pssml_plan(case, annotation_format):
    _adopted(case)
    draft = create(case, annotation_format=annotation_format)
    after = adopt(case, draft)
    kept = after["items"][1]
    assert kept["annotation"]["locked"] is True
    assert kept["annotation"]["delivery"]["instruction"] == "Mark a restrained contrast"
    # No markup may hide the directions that the older format carries.
    assert kept["speech_xml"] is None


def _cast_override():
    return {
        "tts": {
            "service": "openai",
            "model": "model-a",
            "voice": "voice-a",
            "language": "en",
            "casting_enabled": True,
            "performance_enabled": False,
        }
    }


def test_cast_start_is_refused_when_the_revision_lost_its_speaker_plan(case):
    adopted = _adopted(case)
    generation = case["services"]["generation"]
    split = generation.revise_topology(
        case["session_id"],
        case["revision_id"],
        {
            "action": "split",
            "segment_id": case["segment_ids"][1],
            "cursor": 3,
            "text_layer": "display",
        },
    )
    revision_id = split["plan_revision_id"]
    _drop_carried_plan(case, revision_id)
    settings = {"casting_enabled": True}
    with case["services"]["database"].session() as session:
        notice = plans.missing_speaker_plan(session, revision_id, settings)
        assert notice is not None
        assert (notice["plan_id"], notice["plan_revision_id"], notice["purpose"]) == (
            adopted["id"],
            case["revision_id"],
            "delivery",
        )
        assert plans.missing_speaker_plan(session, revision_id, {}) is None
        assert (
            plans.missing_speaker_plan(
                session, revision_id, {"casting_enabled": True, "performance_enabled": True}
            )
            is None
        )
        assert plans.missing_speaker_plan(session, case["revision_id"], settings) is None
    preview = generation.preview_selection(case["session_id"], run_override=_cast_override())
    assert preview["missing_speaker_plan"]["plan_id"] == adopted["id"]
    with pytest.raises(ValueError, match="no adopted speaker plan"):
        generation.start(case["session_id"], run_override=_cast_override())
    started = generation.start(
        case["session_id"], run_override=_cast_override(), allow_without_speaker_plan=True
    )
    assert started["id"]


def test_speaker_plan_refusal_has_one_rule(case):
    adopted = _adopted(case)
    split = case["services"]["generation"].revise_topology(
        case["session_id"],
        case["revision_id"],
        {
            "action": "split",
            "segment_id": case["segment_ids"][1],
            "cursor": 3,
            "text_layer": "display",
        },
    )
    revision_id = split["plan_revision_id"]
    _drop_carried_plan(case, revision_id)
    settings = {"casting_enabled": True}
    with case["services"]["database"].session() as session:
        notice = plans.missing_speaker_plan(session, revision_id, settings)
        assert notice is not None
        with pytest.raises(ValueError) as refused:
            plans.refuse_missing_speaker_plan(session, revision_id, settings)
        # No casting, no guard.
        plans.refuse_missing_speaker_plan(session, revision_id, {})
        # The acknowledgement is the other way through.
        plans.waive_speaker_plan(session, revision_id, adopted["id"])
        plans.refuse_missing_speaker_plan(session, revision_id, settings)
    message = str(refused.value)
    assert message.startswith(
        "Casting is on, but this speech plan has no adopted speaker plan, so its "
        "dialogue would be voiced as narration. "
    )
    assert f"Speech plan revision {notice['revision_number']} adopted one" in message
    assert f"(performance plan {adopted['id']})" in message
    assert '"Generate without the speaker plan" (allow_without_speaker_plan)' in message
    assert (
        "that choice is kept for this revision and the revisions edited or prepared again from it"
        in message
    )


def _lost_plan_revision(case):
    """A revision on the lineage of an adopted plan that carries no plan itself."""
    split = _revise(
        case,
        case["revision_id"],
        action="split",
        segment_id=case["segment_ids"][1],
        cursor=3,
        text_layer="display",
    )
    _drop_carried_plan(case, split["plan_revision_id"])
    return split["plan_revision_id"]


def _first_segment_id(case, revision_id):
    with case["services"]["database"].session() as session:
        return session.scalar(
            select(m.GenerationSegment.id)
            .where(m.GenerationSegment.plan_revision_id == revision_id)
            .order_by(m.GenerationSegment.ordinal)
        )


def _last_segment_id(case, revision_id):
    with case["services"]["database"].session() as session:
        return session.scalar(
            select(m.GenerationSegment.id)
            .where(m.GenerationSegment.plan_revision_id == revision_id)
            .order_by(m.GenerationSegment.ordinal.desc())
        )


def test_a_start_without_the_speaker_plan_is_remembered(case):
    adopted = _adopted(case)
    revision_id = _lost_plan_revision(case)
    generation = case["services"]["generation"]
    with pytest.raises(ValueError, match="no adopted speaker plan"):
        generation.start(case["session_id"], run_override=_cast_override())
    started = generation.start(
        case["session_id"], run_override=_cast_override(), allow_without_speaker_plan=True
    )
    assert started["id"]
    with case["services"]["database"].session() as session:
        assert plans.missing_speaker_plan(session, revision_id, {"casting_enabled": True}) is None
        settings = session.get(m.GenerationPlanRevision, revision_id).settings_json
        assert settings[plans.SPEAKER_PLAN_WAIVER_KEY] == {"plan_id": adopted["id"]}
    preview = generation.preview_selection(case["session_id"], run_override=_cast_override())
    assert preview["missing_speaker_plan"] is None
    # A second start without the flag is not refused by this guard.
    restarted = generation.start(case["session_id"], run_override=_cast_override())
    assert restarted["id"] != started["id"]


def test_a_preview_or_refused_start_does_not_store_the_choice(case):
    _adopted(case)
    revision_id = _lost_plan_revision(case)
    generation = case["services"]["generation"]
    preview = generation.preview_selection(case["session_id"], run_override=_cast_override())
    assert preview["missing_speaker_plan"] is not None
    prepared = generation.prepare_start(
        case["session_id"], run_override=_cast_override(), allow_without_speaker_plan=True
    )
    try:
        assert prepared["speaker_plan_waiver"]
    finally:
        generation.cleanup_prepared_start(prepared)
    with case["services"]["database"].session() as session:
        assert plans.speaker_plan_waiver(session, revision_id) is None


def test_the_choice_follows_topology_edits(case):
    adopted = _adopted(case)
    revision_id = _lost_plan_revision(case)
    with case["services"]["database"].session() as session:
        plans.waive_speaker_plan(session, revision_id, adopted["id"])
    split = _revise(
        case,
        revision_id,
        action="split",
        segment_id=_first_segment_id(case, revision_id),
        cursor=3,
        text_layer="display",
    )
    with case["services"]["database"].session() as session:
        assert plans.speaker_plan_waiver(session, split["plan_revision_id"]) == adopted["id"]
    with case["services"]["database"].immediate_session() as session:
        staged = case["services"]["generation"].revise_topology_in_session(
            session,
            case["session_id"],
            split["plan_revision_id"],
            {
                "action": "split",
                "segment_id": _last_segment_id(case, split["plan_revision_id"]),
                "cursor": 10,
                "text_layer": "display",
            },
            activate=False,
        )
        assert plans.speaker_plan_waiver(session, staged["plan_revision_id"]) == adopted["id"]


def test_restoring_an_unacknowledged_revision_is_not_acknowledged(case):
    adopted = _adopted(case)
    first = _lost_plan_revision(case)
    second = _revise(
        case,
        first,
        action="split",
        segment_id=_first_segment_id(case, first),
        cursor=3,
        text_layer="display",
    )["plan_revision_id"]
    with case["services"]["database"].session() as session:
        plans.waive_speaker_plan(session, second, adopted["id"])
    restored = _revise(case, second, action="restore", target_revision_id=first)["plan_revision_id"]
    with case["services"]["database"].session() as session:
        # The restore writes the target's settings, which never held the choice.
        assert plans.speaker_plan_waiver(session, restored) is None
        with pytest.raises(ValueError, match="no adopted speaker plan"):
            plans.refuse_missing_speaker_plan(session, restored, {"casting_enabled": True})


def test_storing_the_choice_keeps_the_snapshot_guard(case):
    from pandrator.web.generation.generation_start_preparation import snapshot_guard

    adopted = _adopted(case)
    revision_id = _lost_plan_revision(case)
    with case["services"]["database"].session() as session:
        before = snapshot_guard(session, case["session_id"], revision_id)
        plans.waive_speaker_plan(session, revision_id, adopted["id"])
        session.flush()
        after = snapshot_guard(session, case["session_id"], revision_id)
    assert before == after


def test_the_guard_is_off_without_casting_or_with_performance(case):
    _adopted(case)
    revision_id = _lost_plan_revision(case)
    base = {"service": "gemini", "model": "gemini-2.5-flash-tts", "voice": "Kore", "language": "en"}
    with case["services"]["database"].session() as session:
        # Casting on: this is the freeze the guard protects.
        with pytest.raises(ValueError, match="no adopted speaker plan"):
            freeze_speech_snapshot(session, revision_id, {"tts": {**base, "casting_enabled": True}})
        # No casting: a lost plan changes nothing about how blocks are voiced.
        freeze_speech_snapshot(session, revision_id, {"tts": {**base, "casting_enabled": False}})
        # With performance on the refusal is the performance one.
        with pytest.raises(ValueError, match="no adopted performance plan"):
            freeze_speech_snapshot(
                session,
                revision_id,
                {"tts": {**base, "casting_enabled": True, "performance_enabled": True}},
            )


def _set_tts(case, **values):
    """Merge ``values`` into the session's saved TTS settings at their current revision."""
    with case["services"]["database"].session() as session:
        row = session.get(m.SessionSetting, (case["session_id"], "tts"))
        revision, current = (row.revision, dict(row.value_json)) if row else (0, {})
    case["services"]["workspace_settings"].update(
        case["session_id"], "tts", revision, {**current, **values}
    )


def test_performance_on_error_names_the_lineage_plan(case):
    adopted = _adopted(case)
    split = case["services"]["generation"].revise_topology(
        case["session_id"],
        case["revision_id"],
        {
            "action": "split",
            "segment_id": case["segment_ids"][1],
            "cursor": 3,
            "text_layer": "display",
        },
    )
    split_id = split["plan_revision_id"]
    _drop_carried_plan(case, split_id)
    with case["services"]["database"].session() as session:
        named = plans.no_adopted_performance_plan_message(session, split_id)
        bare = plans.no_adopted_performance_plan_message(session, case["revision_id"])
        # The run-start freeze raises the named message.
        with pytest.raises(ValueError) as frozen:
            plans.freeze_performance_snapshot(
                session, split_id, {"tts": {"performance_enabled": True}}
            )
    assert "no adopted performance plan" in named
    assert adopted["id"] in named
    assert named.endswith("Copy it to this revision and adopt it, or disable performance.")
    assert bare == (
        "Performance is enabled, but this speech plan has no adopted performance plan. "
        "Adopt one or disable performance."
    )
    assert str(frozen.value) == named
    # So does the block preview on that revision.
    services = case["services"]
    _set_tts(case, service="openai", voice="voice-a", language="en", performance_enabled=True)
    with services["database"].session() as session:
        segment_id = session.scalar(
            select(m.GenerationSegment.id)
            .where(m.GenerationSegment.plan_revision_id == split_id)
            .order_by(m.GenerationSegment.ordinal)
        )
    with pytest.raises(ValueError) as previewed:
        preview_speech_segment(
            services, case["session_id"], revision_id=split_id, segment_id=segment_id
        )
    assert str(previewed.value) == named
    # And the selection inspector, whose preview reuses the plan it has read.
    from pandrator.web.plans.speech_selection import get_speech_selection_context

    with services["database"].session() as session:
        revision = plan_blocks.block_by_id(session, segment_id).revision
        inspected = get_speech_selection_context(
            services,
            session,
            case["session_id"],
            {
                "revision_id": split_id,
                "segment_id": segment_id,
                "expected_segment_revision": revision,
                "start": 0,
                "end": 1,
            },
        )
    assert inspected["preview"] is None
    assert inspected["preview_error"] == named


def test_copying_the_named_plan_onto_the_split_revision_clears_the_notice(case):
    adopted = _adopted(case)
    generation = case["services"]["generation"]
    split = generation.revise_topology(
        case["session_id"],
        case["revision_id"],
        {
            "action": "split",
            "segment_id": case["segment_ids"][1],
            "cursor": 3,
            "text_layer": "display",
        },
    )
    _drop_carried_plan(case, split["plan_revision_id"])
    listing = (
        case["client"]
        .get(case["base"] + "?plan_revision_id=" + split["plan_revision_id"])
        .get_json()
    )
    assert listing["items"] == []
    assert listing["ancestor_adopted_plan"]["plan_id"] == adopted["id"]
    response = case["post"](
        "",
        {
            "expected_plan_revision_id": split["plan_revision_id"],
            "copy_from_id": adopted["id"],
        },
    )
    assert response.status_code == 201, response.get_json()
    copied = response.get_json()
    # The first block maps one to one with its context. The split halves need
    # review, and so does the last block: it was planned with the whole line
    # before it as context and now follows only its second half.
    assert (copied["copied_count"], copied["skipped_count"]) == (1, 2)
    adopt(case, copied)
    preview = generation.preview_selection(case["session_id"], run_override=_cast_override())
    assert preview["missing_speaker_plan"] is None
    listing = (
        case["client"]
        .get(case["base"] + "?plan_revision_id=" + split["plan_revision_id"])
        .get_json()
    )
    assert listing["ancestor_adopted_plan"] is None


def test_start_route_names_the_lost_speaker_plan_and_accepts_the_acknowledgement(case):
    adopted = _adopted(case)
    split = case["services"]["generation"].revise_topology(
        case["session_id"],
        case["revision_id"],
        {
            "action": "split",
            "segment_id": case["segment_ids"][1],
            "cursor": 3,
            "text_layer": "display",
        },
    )
    _drop_carried_plan(case, split["plan_revision_id"])
    path = f"/api/v1/sessions/{case['session_id']}/generation-runs"
    refused = case["client"].post(
        path, json={"run_override": _cast_override()}, headers=case["headers"]
    )
    assert refused.status_code == 409
    assert adopted["id"] in refused.get_json()["error"]["message"]
    started = case["client"].post(
        path,
        json={"run_override": _cast_override(), "allow_without_speaker_plan": True},
        headers=case["headers"],
    )
    assert started.status_code == 202, started.get_json()


def test_the_acknowledgement_holds_only_for_the_plan_it_names(case):
    earlier = _adopted(case)
    revision_id = _lost_plan_revision(case)
    generation = case["services"]["generation"]
    # A real start records the plan this revision went without.
    started = generation.start(
        case["session_id"], run_override=_cast_override(), allow_without_speaker_plan=True
    )
    assert started["id"]
    _cancel_run(case, started["id"])
    with case["services"]["database"].session() as session:
        assert plans.speaker_plan_waiver(session, revision_id) == earlier["id"]
    # A later plan is made and adopted on that revision.
    later = adopt(case, create(case, expected_plan_revision_id=revision_id))
    assert later["status"] == "adopted"
    split = _revise(
        case,
        revision_id,
        action="split",
        segment_id=_first_segment_id(case, revision_id),
        cursor=3,
        text_layer="display",
    )
    later_revision = split["plan_revision_id"]
    if _has_plan(case, later_revision):
        # No entry survives this edit: the plan rows the edit carried are
        # dropped, which stands for an edit that keeps none of them.
        _drop_carried_plan(case, later_revision)
    with case["services"]["database"].session() as session:
        # The edit copied the acknowledgement, which named the earlier plan.
        assert plans.speaker_plan_waiver(session, later_revision) == earlier["id"]
    with pytest.raises(ValueError) as refused:
        generation.start(case["session_id"], run_override=_cast_override())
    assert f"(performance plan {later['id']})" in str(refused.value)
    retried = generation.start(
        case["session_id"], run_override=_cast_override(), allow_without_speaker_plan=True
    )
    assert retried["id"]
    with case["services"]["database"].session() as session:
        settings = session.get(m.GenerationPlanRevision, later_revision).settings_json
        assert settings[plans.SPEAKER_PLAN_WAIVER_KEY] == {"plan_id": later["id"]}


def _cancel_run(case, run_id):
    """Leave the session idle: no worker runs in the test to finish the run."""
    with case["services"]["database"].session() as session:
        run = session.get(m.GenerationRun, run_id)
        run.status = "cancelled"
        if run.job_id is not None:
            session.get(m.Job, run.job_id).status = "cancelled"


def test_an_acknowledgement_for_another_plan_does_not_count(case):
    adopted = _adopted(case)
    revision_id = _lost_plan_revision(case)
    settings = {"casting_enabled": True}
    with case["services"]["database"].session() as session:
        plans.waive_speaker_plan(session, revision_id, "some-earlier-plan")
        assert plans.speaker_plan_waiver(session, revision_id) == "some-earlier-plan"
        notice = plans.missing_speaker_plan(session, revision_id, settings)
        assert notice is not None and notice["plan_id"] == adopted["id"]
        # A value that names no plan is no acknowledgement at all.
        revision = session.get(m.GenerationPlanRevision, revision_id)
        revision.settings_json = {**revision.settings_json, plans.SPEAKER_PLAN_WAIVER_KEY: True}
        assert plans.speaker_plan_waiver(session, revision_id) is None
        assert plans.missing_speaker_plan(session, revision_id, settings) is not None
        plans.waive_speaker_plan(session, revision_id, adopted["id"])
        assert plans.missing_speaker_plan(session, revision_id, settings) is None


def _has_plan(case, revision_id):
    with case["services"]["database"].session() as session:
        return (
            session.scalar(
                select(m.PerformancePlan.id).where(
                    m.PerformancePlan.plan_revision_id == revision_id
                )
            )
            is not None
        )


def test_a_stale_ancestor_plan_can_still_be_copied_across_a_split(case):
    adopted = _adopted(case)
    _change(case, 0, text="The request was rejected outright.")
    split = case["services"]["generation"].revise_topology(
        case["session_id"],
        case["revision_id"],
        {
            "action": "split",
            "segment_id": case["segment_ids"][0],
            "cursor": 3,
            "text_layer": "display",
        },
    )
    _drop_carried_plan(case, split["plan_revision_id"])
    with case["services"]["database"].session() as session:
        notice = plans.ancestor_adopted_plan(
            session, split["plan_revision_id"], session_id=case["session_id"]
        )
        assert notice is not None and notice["plan_id"] == adopted["id"]
        # Another project cannot read it through this revision.
        assert (
            plans.ancestor_adopted_plan(
                session, split["plan_revision_id"], session_id="another-session"
            )
            is None
        )
    response = case["post"](
        "",
        {"expected_plan_revision_id": split["plan_revision_id"], "copy_from_id": adopted["id"]},
    )
    assert response.status_code == 201, response.get_json()
    copied = response.get_json()
    # The edited block is gone; the locked middle entry and the last block,
    # whose neighbour did not change, map one to one onto the split revision.
    assert (copied["copied_count"], copied["skipped_count"]) == (2, 1)
    items = _items(copied)
    assert items[split["lineage"][case["segment_ids"][1]][0]]["annotation"] is not None
    assert items[split["lineage"][case["segment_ids"][2]][0]]["annotation"] is not None


def _split_first_block(case):
    return case["services"]["generation"].revise_topology(
        case["session_id"],
        case["revision_id"],
        {
            "action": "split",
            "segment_id": case["segment_ids"][0],
            "cursor": 3,
            "text_layer": "display",
        },
    )


@pytest.mark.parametrize("neighbour_changed", [False, True])
def test_copy_across_revisions_compares_the_target_context(case, neighbour_changed):
    adopted = _adopted(case, locked=False)
    split = _split_first_block(case)
    first, middle, last = (split["lineage"][key] for key in case["segment_ids"])
    if neighbour_changed:
        # Only the target revision changes: the plan's own revision still
        # matches it, so the source looks current.
        with case["services"]["database"].session() as session:
            plan_blocks.block_by_id(session, middle[0]).text = "Mary said nothing at all."
    response = case["post"](
        "",
        {"expected_plan_revision_id": split["plan_revision_id"], "copy_from_id": adopted["id"]},
    )
    assert response.status_code == 201, response.get_json()
    copied = response.get_json()
    items = _items(copied)
    # The last block was planned with the middle line as context.
    assert (items[last[0]]["annotation"] is None) is neighbour_changed
    # The middle block follows half of the split line now, so it needs review
    # either way; the split halves are new blocks.
    assert items[middle[0]]["annotation"] is None
    expected = (0, 3) if neighbour_changed else (1, 2)
    assert (copied["copied_count"], copied["skipped_count"]) == expected


def test_copy_of_stale_plan_ignores_an_oversized_source_block_it_drops(case):
    adopted = _adopted(case)
    long_text = "word " * 4801
    _change(case, 0, text=long_text)
    split = case["services"]["generation"].revise_topology(
        case["session_id"],
        case["revision_id"],
        {
            "action": "split",
            "segment_id": case["segment_ids"][0],
            "cursor": 12000,
            "text_layer": "display",
        },
    )
    response = case["post"](
        "",
        {"expected_plan_revision_id": split["plan_revision_id"], "copy_from_id": adopted["id"]},
    )
    assert response.status_code == 201, response.get_json()
    copied = response.get_json()
    # The oversized block is a changed block; the locked middle entry and the
    # last block, whose neighbour did not change, still map.
    assert (copied["copied_count"], copied["skipped_count"]) == (2, 1)


def test_an_ancestor_plan_far_back_in_the_history_can_be_named_and_copied(case):
    adopted = _adopted(case)
    split = case["services"]["generation"].revise_topology(
        case["session_id"],
        case["revision_id"],
        {
            "action": "split",
            "segment_id": case["segment_ids"][1],
            "cursor": 3,
            "text_layer": "display",
        },
    )
    _drop_carried_plan(case, split["plan_revision_id"])
    # Put 120 revisions that change nothing between the plan's revision and
    # the split, more than the copy's old walk allowed.
    with case["services"]["database"].session() as session:
        origin = session.get(m.GenerationPlanRevision, case["revision_id"])
        parent = origin.id
        for step in range(120):
            revision = m.GenerationPlanRevision(
                plan_id=origin.plan_id,
                parent_revision_id=parent,
                revision_number=10_000 + step,
                settings_json={},
                operation_json={
                    "action": "edit",
                    "lineage": {key: [key] for key in case["segment_ids"]},
                },
                content_hash=f"history-{step}",
            )
            session.add(revision)
            session.flush()
            parent = revision.id
        session.get(m.GenerationPlanRevision, split["plan_revision_id"]).parent_revision_id = parent
    with case["services"]["database"].session() as session:
        notice = plans.ancestor_adopted_plan(session, split["plan_revision_id"])
        assert notice is not None and notice["plan_id"] == adopted["id"]
    response = case["post"](
        "",
        {"expected_plan_revision_id": split["plan_revision_id"], "copy_from_id": adopted["id"]},
    )
    assert response.status_code == 201, response.get_json()
    assert (response.get_json()["copied_count"], response.get_json()["skipped_count"]) == (1, 2)


def _revise(case, revision_id, **operation):
    """One topology revision through the public service."""
    return case["services"]["generation"].revise_topology(
        case["session_id"], revision_id, operation
    )


def _segment_markup(case, segment_id):
    """The markup the revision wrote for a block, before any plan."""
    with case["services"]["database"].session() as session:
        row = plan_blocks.block_by_id(session, segment_id)
        return (row.speech_plan_json or {}).get("speech_xml")


def _segment_spoken(case, segment_id):
    with case["services"]["database"].session() as session:
        row = plan_blocks.block_by_id(session, segment_id)
        return row.optimized_text or row.text or ""


def _entry_structure(case, segment_id, markup):
    """An entry's public structure, without its own block ID and markup."""
    parsed = parse_speech_markup(
        markup,
        expected_segment_id=segment_id,
        expected_text=_segment_spoken(case, segment_id),
    )
    return {
        key: value for key, value in parsed.public().items() if key not in {"segment_id", "xml"}
    }


def _freeze(case, revision_id):
    snapshot: dict = {}
    with case["services"]["database"].session() as session:
        plans.freeze_performance_snapshot(session, revision_id, snapshot)
    return snapshot


def test_a_split_carries_an_xml_plan_without_a_new_review(case):
    adopted = _adopted_xml(case)
    first, middle, last = case["segment_ids"]
    result = _revise(
        case,
        case["revision_id"],
        action="split",
        segment_id=last,
        cursor=18,
        text_layer="display",
    )
    assert result["review_required"]["performance"] is False
    carried = get(case, {"id": result["carried_performance_plan_id"]})
    assert carried["status"] == "adopted" and not carried["stale"]
    assert carried["carried_from_id"] == adopted["id"]
    assert carried["plan_revision_id"] == result["plan_revision_id"]
    assert [item["id"] for item in carried["items"]] == result["segment_ids"]
    source, items = _items(adopted), _items(carried)
    # Each half's entry is the markup the split wrote for it.
    for half in result["lineage"][last]:
        assert items[half]["speech_xml"] == _segment_markup(case, half)
    # Every untouched block keeps its entry with only the block ID changed.
    for old in (first, middle):
        (new,) = result["lineage"][old]
        assert items[new]["speech_xml"] == source[old]["speech_xml"].replace(
            f'id="{old}"', f'id="{new}"'
        )
        assert items[new]["annotation"] == source[old]["annotation"]
    snapshot = _freeze(case, result["plan_revision_id"])
    assert snapshot["performance_snapshot"]["id"] == carried["id"]
    for item in carried["items"]:
        assert (
            plans.speech_markup_for_segment(snapshot, item["id"], item["spoken_text"]) is not None
        )


def test_a_merge_carries_an_xml_plan_without_a_new_review(case):
    adopted = _adopted_xml(case)
    first, middle, last = case["segment_ids"]
    result = _revise(
        case,
        case["revision_id"],
        action="merge",
        left_segment_id=first,
        right_segment_id=middle,
    )
    assert result["review_required"]["performance"] is False
    carried = get(case, {"id": result["carried_performance_plan_id"]})
    assert carried["status"] == "adopted" and not carried["stale"]
    assert carried["carried_from_id"] == adopted["id"]
    (merged,) = result["lineage"][first]
    assert result["lineage"][middle] == [merged]
    source, items = _items(adopted), _items(carried)
    assert items[merged]["speech_xml"] == _segment_markup(case, merged)
    (new_last,) = result["lineage"][last]
    assert items[new_last]["speech_xml"] == source[last]["speech_xml"].replace(
        f'id="{last}"', f'id="{new_last}"'
    )
    snapshot = _freeze(case, result["plan_revision_id"])
    for item in carried["items"]:
        assert (
            plans.speech_markup_for_segment(snapshot, item["id"], item["spoken_text"]) is not None
        )


def test_a_batch_of_edits_carries_an_xml_plan(case):
    adopted = _adopted_xml(case)
    first, middle, last = case["segment_ids"]
    revision = case["revision_id"]
    response = case["client"].post(
        f"/api/v1/sessions/{case['session_id']}/generation-plan/topology/batch",
        json={
            "expected_revision_id": revision,
            "operations": [
                {"action": "split", "segment_id": last, "cursor": 18},
                {"action": "merge", "left_segment_id": first, "right_segment_id": middle},
            ],
        },
        headers={
            **case["headers"],
            "If-Match": f'"{revision}"',
            "Idempotency-Key": str(uuid.uuid4()),
        },
    )
    assert response.status_code == 201, response.get_json()
    result = response.get_json()
    assert result["review_required"]["performance"] is False
    carried = get(case, {"id": result["carried_performance_plan_id"]})
    assert carried["status"] == "adopted" and not carried["stale"]
    assert carried["carried_from_id"] == adopted["id"]
    # The merge and the two halves: one entry for every block.
    assert carried["total"] == result["segment_count"]
    assert carried["review_segment_count"] == 0
    _freeze(case, result["plan_revision_id"])


def test_a_split_then_merge_returns_the_original_markup(case):
    # A plain XML entry: the split writes each half's markup, the merge joins
    # them back, and the carried entry must read as the one it came from.
    first, middle, last = case["segment_ids"]
    plan = create(case, annotation_format="xml")
    items = [
        {
            "segment_id": identifier,
            "speech_xml": f'<segment id="{identifier}">{text}</segment>',
        }
        for identifier, text in zip(
            (first, middle, last),
            (
                "The request was rejected.",
                "Yet this defeat would be temporary.",
                "Membership doubled soon afterwards.",
            ),
            strict=True,
        )
    ]
    edited = case["post"](
        "/" + plan["id"],
        {"expected_version": plan["version"], "items": items},
        method="patch",
    )
    assert edited.status_code == 200, edited.get_json()
    adopted = adopt(case, get(case, plan))
    split = _revise(
        case,
        case["revision_id"],
        action="split",
        segment_id=last,
        cursor=18,
        text_layer="display",
    )
    left, right = split["lineage"][last]
    merged = _revise(
        case,
        split["plan_revision_id"],
        action="merge",
        left_segment_id=left,
        right_segment_id=right,
    )
    (new,) = merged["lineage"][left]
    carried = get(case, {"id": merged["carried_performance_plan_id"]})
    original = _items(adopted)[last]["speech_xml"]
    assert _entry_structure(case, new, _items(carried)[new]["speech_xml"]) == (
        _entry_structure(case, last, original)
    )


def test_a_split_of_a_legacy_plan_marks_only_the_new_blocks_for_review(case):
    adopted = _adopted(case)
    first, middle, last = case["segment_ids"]
    result = _revise(
        case,
        case["revision_id"],
        action="split",
        segment_id=last,
        cursor=10,
        text_layer="display",
    )
    assert result["review_required"]["performance"] is True
    carried = get(case, {"id": result["carried_performance_plan_id"]})
    assert carried["status"] == "adopted" and carried["stale"]
    assert carried["carried_from_id"] == adopted["id"]
    halves = result["lineage"][last]
    assert carried["review_segment_count"] == 2
    assert {segment["id"] for segment in carried["review_segments"]} == set(halves)
    source, items = _items(adopted), _items(carried)
    for old in (first, middle):
        (new,) = result["lineage"][old]
        assert items[new]["annotation"] == source[old]["annotation"]


def test_a_split_carries_a_stale_plan_block_by_block(case):
    adopted = _adopted_xml(case)
    first, middle, last = case["segment_ids"]
    # One fitted edit and one that needs review, as the stale-plan tests use.
    _change(case, 0, text="The request was firmly rejected.")
    _change(case, 1, text="Temporary.")
    source = get(case, adopted)
    assert source["stale"] and [segment["id"] for segment in source["review_segments"]] == [middle]
    result = _revise(
        case,
        case["revision_id"],
        action="split",
        segment_id=last,
        cursor=18,
        text_layer="display",
    )
    assert result["review_required"]["performance"] is True
    carried = get(case, {"id": result["carried_performance_plan_id"]})
    assert carried["stale"] and carried["carried_from_id"] == adopted["id"]
    (new_middle,) = result["lineage"][middle]
    assert [segment["id"] for segment in carried["review_segments"]] == [new_middle]
    items = _items(carried)
    for half in result["lineage"][last]:
        assert items[half]["speech_xml"] == _segment_markup(case, half)


def test_a_split_of_a_block_that_needs_review_stays_in_review(case):
    adopted = _adopted_xml(case)
    middle = case["segment_ids"][1]
    _change(case, 1, speaker="B")
    assert get(case, adopted)["review_segment_count"] == 1
    result = _revise(
        case,
        case["revision_id"],
        action="split",
        segment_id=middle,
        cursor=5,
        text_layer="display",
    )
    assert result["review_required"]["performance"] is True
    carried = get(case, {"id": result["carried_performance_plan_id"]})
    assert carried["carried_from_id"] == adopted["id"]
    assert carried["review_segment_count"] == 2
    assert {segment["id"] for segment in carried["review_segments"]} == set(
        result["lineage"][middle]
    )


def test_a_locked_entry_stays_locked_on_both_halves(case):
    _adopted_xml(case)
    first = case["segment_ids"][0]
    result = _revise(
        case,
        case["revision_id"],
        action="split",
        segment_id=first,
        cursor=11,
        text_layer="display",
    )
    items = _items(get(case, {"id": result["carried_performance_plan_id"]}))
    for half in result["lineage"][first]:
        assert items[half]["annotation"]["locked"] is True


def test_a_carried_legacy_plan_made_before_structure_fields_reviews_only_the_new_blocks(case):
    adopted = _adopted(case)
    with case["services"]["database"].session() as session:
        plan = session.get(m.PerformancePlan, adopted["id"])
        units = performance_entries.unit_map(session, plan)
        performance_entries.set_units(
            session,
            plan,
            [
                {
                    key: value
                    for key, value in unit.items()
                    if key not in {"speaker", "language", "node_kind", "section_id"}
                }
                for unit in units.values()
            ],
        )
    last = case["segment_ids"][2]
    result = _revise(
        case,
        case["revision_id"],
        action="split",
        segment_id=last,
        cursor=10,
        text_layer="display",
    )
    carried = get(case, {"id": result["carried_performance_plan_id"]})
    assert carried["stale"] and carried["carried_from_id"] == adopted["id"]
    assert carried["review_segment_count"] == 2
    assert {segment["id"] for segment in carried["review_segments"]} == set(result["lineage"][last])


def test_a_staged_revision_carries_the_plan(case):
    adopted = _adopted_xml(case)
    generation = case["services"]["generation"]
    with case["services"]["database"].immediate_session() as session:
        result = generation.revise_topology_in_session(
            session,
            case["session_id"],
            case["revision_id"],
            {
                "action": "split",
                "segment_id": case["segment_ids"][2],
                "cursor": 18,
                "text_layer": "display",
            },
            activate=False,
        )
        carried = session.scalar(
            select(m.PerformancePlan).where(
                m.PerformancePlan.plan_revision_id == result["plan_revision_id"],
                m.PerformancePlan.status == "adopted",
            )
        )
        assert carried is not None
        assert carried.settings_json["carried_from_plan_id"] == adopted["id"]
        assert [unit["id"] for unit in performance_entries.units(session, carried)] == result[
            "segment_ids"
        ]


def test_frozen_block_scope_reads_each_per_block_map_and_its_intersection():
    from pandrator.web.db.frozen_scope import frozen_block_scope, outside_frozen_scope

    # Neither map: the snapshot speaks for every block, as stored snapshots do.
    assert frozen_block_scope({}) is None
    assert frozen_block_scope({"tts": {"voice": "Kore"}}) is None
    # One map, its own scope.
    assert frozen_block_scope(
        {"performance_snapshot": {"annotations": {}, "scope": ["b", "a"]}}
    ) == frozenset({"a", "b"})
    # Both maps: only a block each one froze can be read from both.
    assert frozen_block_scope(
        {
            "generation_control_snapshot": {"segments": {"a": {}, "b": {}}, "scope": ["a", "b"]},
            "performance_snapshot": {"annotations": {"b": {}}, "scope": ["b", "c"]},
        }
    ) == frozenset({"b"})
    # A per-block freeze without a scope is not a scope to intersect with.
    assert frozen_block_scope(
        {
            "generation_control_snapshot": {"segments": {}, "scope": ["a"]},
            "performance_snapshot": {"annotations": {}},
        }
    ) == frozenset({"a"})
    # A snapshot that is not a mapping speaks for every block.
    assert frozen_block_scope(None) is None
    assert frozen_block_scope([]) is None
    for invalid in ("a", 1, {"a": 1}, ["a", 1], [None]):
        with pytest.raises(ValueError, match="Invalid frozen scope"):
            frozen_block_scope({"generation_control_snapshot": {"scope": invalid}})
    with pytest.raises(ValueError, match="Invalid frozen scope"):
        frozen_block_scope({"performance_snapshot": {"scope": "a"}})

    # One per-block freeze: only a present scope leaves a block out.
    assert outside_frozen_scope({"scope": ["a", "b"]}, "b") is False
    assert outside_frozen_scope({"scope": ["a", "b"]}, "c") is True
    assert outside_frozen_scope({"segments": {"a": {}}}, "c") is False
    assert outside_frozen_scope(None, "c") is False
    with pytest.raises(ValueError, match="Invalid frozen scope"):
        outside_frozen_scope({"scope": 3}, "c")


# The characters a plan freezes ------------------------------------------------
#
# A plan with no character dictionary of its own (every pSSML plan made without
# a markup-carrying copy) has to freeze the project's characters: a block's own
# markup was written against them, and the freeze reads it with them.


def _characters(case, characters):
    from pandrator.web.cast.generation_controls import save_generation_controls

    with case["services"]["database"].session() as session:
        return save_generation_controls(
            session,
            case["session_id"],
            expected_revision=len(characters) - 1,
            characters=characters,
        )


def _add_characters(case, characters, *, expected_revision=0):
    from pandrator.web.cast.generation_controls import save_generation_controls

    with case["services"]["database"].session() as session:
        save_generation_controls(
            session,
            case["session_id"],
            expected_revision=expected_revision,
            characters=characters,
        )


def _give_block_dialogue_markup(case, index=0, *, character="fred", by_name=None):
    """Store a source markup naming ``character`` around the block's own text."""

    segment_id = case["segment_ids"][index]
    with case["services"]["database"].session() as session:
        block = plan_blocks.block_by_id(session, segment_id)
        text = block.optimized_text or block.text
        speaker = f'n="{by_name}"' if by_name is not None else f'ref="{character}"'
        block.speech_plan_json = {
            "speech_xml": (
                f'<segment id="{segment_id}"><dialogue>'
                f"<speaker {speaker}>{text}</speaker>"
                "</dialogue></segment>"
            )
        }
    return segment_id


def _project_characters(case):
    from pandrator.web.cast.generation_controls import get_generation_controls

    with case["services"]["database"].session() as session:
        controls = get_generation_controls(session, case["session_id"])
    return controls["characters"], controls["revision"]


def _frozen_performance(case, revision_id=None):
    """Freeze the revision as a start does, with performance on."""
    _set_tts(
        case,
        service="gemini",
        model="gemini-2.5-flash-tts",
        voice="Kore",
        language="en",
        performance_enabled=True,
    )
    snapshot = case["services"]["workspace_settings"].resolve(
        case["session_id"], sections=["tts", "audio"]
    )[0]
    with case["services"]["database"].session() as session:
        freeze_speech_snapshot(session, revision_id or case["revision_id"], snapshot)
    return snapshot["performance_snapshot"]


def test_a_pssml_plan_lists_a_book_with_speaker_markup(case):
    """The page of blocks reads each block's own markup against the project's cast."""
    _add_characters(case, [{"id": "fred", "display_name": "Fred"}])
    _give_block_dialogue_markup(case)
    _set_tts(case, performance_enabled=True)
    adopted = adopt(case, create(case))
    # The plan stores no dictionary of its own; the freeze supplies the project's.
    with case["services"]["database"].session() as session:
        row = session.get(m.PerformancePlan, adopted["id"])
        assert "character_dictionary" not in row.settings_json

    listing = case["services"]["generation"].list_segments(case["session_id"])
    assert len(listing["items"]) == 3
    response = case["client"].get(
        f"/api/v1/sessions/{case['session_id']}/generation-segments",
        headers=case["headers"],
    )
    assert response.status_code == 200, response.get_json()


def test_a_pssml_plan_freezes_the_projects_characters(case):
    _add_characters(case, [{"id": "fred", "display_name": "Fred"}])
    _give_block_dialogue_markup(case)
    adopt(case, create(case))
    characters, revision = _project_characters(case)
    frozen = _frozen_performance(case)
    assert frozen["character_dictionary"] == characters
    assert frozen["character_dictionary_revision"] == revision


def test_an_xml_plan_freezes_its_own_characters(case):
    """A later change of the project's cast does not reach a frozen XML plan."""
    _add_characters(case, [{"id": "fred", "display_name": "Fred"}])
    _give_block_dialogue_markup(case)
    adopt(case, create(case, annotation_format="xml"))
    _add_characters(
        case,
        [
            {"id": "fred", "display_name": "Fred"},
            {"id": "wilma", "display_name": "Wilma"},
        ],
        expected_revision=1,
    )
    frozen = _frozen_performance(case)
    assert [item["id"] for item in frozen["character_dictionary"]] == ["fred"]


def test_a_pssml_plan_copied_from_markup_freezes_its_own_characters(case):
    """A pSSML plan that stores a dictionary keeps it, as the XML plan does."""
    _add_characters(case, [{"id": "fred", "display_name": "Fred"}])
    first = case["segment_ids"][0]
    draft = create(case, annotation_format="xml")
    edited = case["post"](
        "/" + draft["id"],
        {
            "expected_version": draft["version"],
            "items": [
                {
                    "segment_id": first,
                    "speech_xml": (
                        f'<segment id="{first}"><dialogue>'
                        '<speaker ref="fred">The request was rejected.</speaker>'
                        "</dialogue></segment>"
                    ),
                }
            ],
        },
        method="patch",
    )
    assert edited.status_code == 200, edited.get_json()
    adopt(case, edited.get_json())
    copied = create(
        case,
        annotation_format="pssml",
        mode="manual",
        copy_from_id=edited.get_json()["id"],
    )
    with case["services"]["database"].session() as session:
        row = session.get(m.PerformancePlan, copied["id"])
        assert "character_dictionary" in row.settings_json
    _add_characters(
        case,
        [
            {"id": "fred", "display_name": "Fred"},
            {"id": "wilma", "display_name": "Wilma"},
        ],
        expected_revision=1,
    )
    adopt(case, copied)
    frozen = _frozen_performance(case)
    assert [item["id"] for item in frozen["character_dictionary"]] == ["fred"]


# An edit that fits keeps the plan current -------------------------------------
#
# A plan fits its revision while its base signature equals the revision's. An
# edit of a block's content changes that signature, and when every block the
# judgement covers still fits, the plan's entries for the changed blocks are
# rewritten and the plan is stamped with the new signature.

STALE_PLAN = "The accepted words or speech-block structure changed. This performance plan is stale."


def _block_markup(segment_id: str, text: str, *, speaker: bool) -> str:
    inner = f'<speaker ref="alice">{text}</speaker>' if speaker else text
    return f'<segment id="{segment_id}">{inner}</segment>'


def _segment_texts(case) -> list[str]:
    with case["services"]["database"].session() as session:
        return [
            plan_blocks.block_by_id(session, segment_id).text for segment_id in case["segment_ids"]
        ]


def _review_plan(case) -> None:
    """Approve the revision, so an editorial edit takes the edit-copy path."""
    with case["services"]["database"].session() as session:
        signature = plans.plan_signature(session, case["revision_id"])
    response = case["client"].post(
        f"/api/v1/sessions/{case['session_id']}/generation-plan/review",
        json={"revision_id": case["revision_id"], "content_signature": signature},
        headers={**case["headers"], "Idempotency-Key": str(uuid.uuid4())},
    )
    assert response.status_code in (200, 201), response.get_json()


def _planned_book(case, *, locked_index=None, reviewed=False):
    """An adopted XML speaker plan with an entry for every block.

    Block 0 carries dialogue markup for a character, the others narration.
    """
    from pandrator.web.cast.generation_controls import save_generation_controls

    with case["services"]["database"].session() as session:
        save_generation_controls(
            session,
            case["session_id"],
            expected_revision=0,
            characters=[{"id": "alice", "display_name": "Alice"}],
        )
    texts = _segment_texts(case)
    plan = create(case, annotation_format="xml")
    items = [
        {
            "segment_id": segment_id,
            "speech_xml": _block_markup(segment_id, texts[index], speaker=index == 0),
            **({"locked": True} if index == locked_index else {}),
        }
        for index, segment_id in enumerate(case["segment_ids"])
    ]
    response = case["post"](
        "/" + plan["id"],
        {"expected_version": plan["version"], "items": items},
        method="patch",
    )
    assert response.status_code == 200, response.get_json()
    adopted = adopt(case, response.get_json())
    assert adopted["status"] == "adopted" and adopted["analysed_count"] == 3
    if reviewed:
        _review_plan(case)
    return adopted


def _active_plan(case):
    """The active revision, its blocks and the plan adopted on it."""
    with case["services"]["database"].session() as session:
        plan = session.scalar(
            select(m.GenerationPlan).where(m.GenerationPlan.session_id == case["session_id"])
        )
        revision = plan.active_revision_id
        blocks = list(
            session.scalars(
                select(m.GenerationSegment)
                .where(m.GenerationSegment.plan_revision_id == revision)
                .order_by(m.GenerationSegment.ordinal)
            )
        )
        return revision, blocks, plans._adopted_plan(session, revision)


def _text_edit(case, block, text: str):
    """One plain text edit through the function the PATCH route calls."""
    from pandrator.web.cast.project_segment_settings import write_project_segment_settings

    return write_project_segment_settings(
        case["services"]["database"],
        case["services"]["paths"],
        case["services"]["workspace_settings"],
        case["services"]["generation"],
        segment_id=block.id,
        expected_revision=block.revision,
        changes={"text": text},
        idempotency=None,
        principal=None,
        idempotency_key=None,
    )


def _entry(case, plan_id: str, block_id: str):
    """The plan's stored unit and annotation for one block."""
    with case["services"]["database"].session() as session:
        plan = session.get(m.PerformancePlan, plan_id)
        return (
            performance_entries.unit(session, plan, block_id),
            performance_entries.annotations(session, plan, [block_id]).get(block_id),
        )


def _fits(case, revision_id: str):
    with case["services"]["database"].session() as session:
        return plans.adopted_plan_fits(session, revision_id)


def _inspector_works(case, revision_id: str, block, end: int, *, apply=True, unlock_locked=False):
    """The inspector's context, preview and apply for one block's range."""
    from pandrator.web.plans.speech_selection import (
        apply_speech_selection,
        get_speech_selection_context,
        preview_speech_selection,
    )

    services = case["services"]
    request = {
        "revision_id": revision_id,
        "segment_id": block.id,
        "expected_segment_revision": block.revision,
        "start": 0,
        "end": end,
    }
    with services["database"].session() as session:
        context = get_speech_selection_context(services, session, case["session_id"], dict(request))
        preview = preview_speech_selection(
            services,
            session,
            case["session_id"],
            {**request, "speaker": "character", "character_id": "alice"},
        )
        applied = None
        if apply:
            applied = apply_speech_selection(
                services,
                session,
                case["session_id"],
                {
                    **request,
                    "speaker": "character",
                    "character_id": "alice",
                    "expected_preview_revision": preview["preview_revision"],
                    "unlock_locked": unlock_locked,
                },
            )
    assert context["segment_id"] == block.id
    assert preview["preview_revision"]
    return applied


def test_an_edit_that_fits_keeps_the_plan_current(case):
    adopted = _planned_book(case)
    revision = case["revision_id"]
    blocks = _active_plan(case)[1]
    narration = blocks[1]
    new_text = "Yet this reverse would be temporary."
    result = _text_edit(case, narration, new_text)
    assert result.value["id"] == narration.id

    revision_now, blocks_now, plan = _active_plan(case)
    assert revision_now == revision and plan.id == adopted["id"]
    assert _fits(case, revision_now)
    unit, record = _entry(case, plan.id, narration.id)
    assert unit["spoken_text"] == new_text
    assert unit["text_hash"] == content_hash(new_text)
    assert new_text in record_markup(record)

    page = get(case, {"id": plan.id})
    assert page["stale"] is False
    assert page["review_segment_count"] == 0

    # The inspector reads the plan again, on an untouched block and on the
    # edited one.
    for block, end in (
        (blocks_now[2], len(blocks_now[2].text)),
        (blocks_now[1], len(new_text)),
    ):
        _inspector_works(case, revision_now, block, end)


def test_an_edit_that_fits_on_an_edit_copy_detaches_the_shared_entry(case):
    adopted = _planned_book(case, reviewed=True)
    blocks = _active_plan(case)[1]
    narration = blocks[1]
    old_text = narration.text
    new_text = "Yet this reverse would be temporary."
    result = _text_edit(case, narration, new_text)

    forked, blocks_now, plan = _active_plan(case)
    assert forked != case["revision_id"]
    assert plan.settings_json["carried_from_plan_id"] == adopted["id"]
    assert _fits(case, forked)
    edited_id = result.value["id"]
    assert edited_id != narration.id
    unit, record = _entry(case, plan.id, edited_id)
    assert unit["spoken_text"] == new_text and unit["text_hash"] == content_hash(new_text)
    assert new_text in record_markup(record)
    # The source revision's plan keeps the entry the two shared, unchanged.
    source_unit, _record = _entry(case, adopted["id"], narration.id)
    assert source_unit["spoken_text"] == old_text
    assert source_unit["text_hash"] == content_hash(old_text)


def test_an_edit_inside_a_voiced_string_keeps_the_plan_and_its_markup(case):
    _planned_book(case)
    blocks = _active_plan(case)[1]
    dialogue = blocks[0]
    new_text = dialogue.text.replace("rejected", "refused")
    result = _text_edit(case, dialogue, new_text)
    edited_id = result.value["id"]

    revision_now, blocks_now, plan = _active_plan(case)
    assert _fits(case, revision_now)
    unit, record = _entry(case, plan.id, edited_id)
    assert unit["spoken_text"] == new_text
    assert 'speaker ref="alice"' in record_markup(record)
    assert new_text in record_markup(record)
    _inspector_works(case, revision_now, blocks_now[0], len(new_text))


def test_a_change_at_the_edge_of_a_voiced_string_leaves_the_plan_stale(case):
    _planned_book(case)
    blocks = _active_plan(case)[1]
    dialogue = blocks[0]
    before = _entry(case, _active_plan(case)[2].id, dialogue.id)
    new_text = dialogue.text + " Indeed."
    result = _text_edit(case, dialogue, new_text)
    edited_id = result.value["id"]

    revision_now, _blocks_now, plan = _active_plan(case)
    assert _fits(case, revision_now) is False
    with case["services"]["database"].session() as session:
        validity = plans.plan_validity(session, plan, revision_now)
    assert [segment_id for _ordinal, segment_id in validity.review] == [edited_id]
    # Nothing about the plan changed: the entries are as they were.
    assert _entry(case, plan.id, edited_id) == before
    page = get(case, {"id": plan.id})
    assert page["stale"] is True and page["review_segment_count"] == 1

    # A start is refused, naming the block, as before.
    with case["services"]["database"].session() as session:
        with pytest.raises(ValueError) as refused:
            freeze_speech_snapshot(
                session,
                revision_now,
                {
                    "tts": {
                        "service": "gemini",
                        "model": "gemini-2.5-flash-tts",
                        "voice": "Kore",
                        "language": "en",
                        "performance_enabled": True,
                    }
                },
            )
    assert "1 block changed after the speaker plan was adopted" in str(refused.value)
    assert edited_id in str(refused.value)


def test_an_edit_that_fits_keeps_a_locked_entry_locked(case):
    _planned_book(case, locked_index=1)
    blocks = _active_plan(case)[1]
    narration = blocks[1]
    new_text = "Yet this reverse would be temporary."
    result = _text_edit(case, narration, new_text)

    revision_now, blocks_now, plan = _active_plan(case)
    assert _fits(case, revision_now)
    unit, record = _entry(case, plan.id, result.value["id"])
    assert unit["spoken_text"] == new_text
    assert record["locked"] is True
    _inspector_works(case, revision_now, blocks_now[1], len(new_text), unlock_locked=True)


def test_a_later_edit_heals_a_plan_an_earlier_edit_left_stale(case):
    from pandrator.web.generation import generation_segment_edits

    _planned_book(case)
    revision = case["revision_id"]
    blocks = _active_plan(case)[1]
    first_text = "Yet this reverse would be temporary."
    second_text = "Membership tripled soon afterwards."
    with patch.object(generation_segment_edits, "follow_block_edits", lambda *args, **kwargs: None):
        _text_edit(case, blocks[1], first_text)
    revision_now, blocks_now, plan = _active_plan(case)
    assert revision_now == revision
    assert _fits(case, revision_now) is False

    _text_edit(case, blocks_now[2], second_text)
    revision_now, blocks_now, plan = _active_plan(case)
    assert _fits(case, revision_now)
    for block, text in ((blocks_now[1], first_text), (blocks_now[2], second_text)):
        unit, record = _entry(case, plan.id, block.id)
        assert unit["spoken_text"] == text
        assert unit["text_hash"] == content_hash(text)
        assert text in record_markup(record)


def test_a_batch_edit_that_fits_keeps_the_plan_current(case):
    _planned_book(case)
    blocks = _active_plan(case)[1]
    texts = {
        blocks[1].id: "Yet this reverse would be temporary.",
        blocks[2].id: "Membership tripled soon afterwards.",
    }
    updates = [
        {"id": block.id, "revision": block.revision, "changes": {"text": text}}
        for block in (blocks[1], blocks[2])
        for text in [texts[block.id]]
    ]
    case["services"]["generation"].update_segments(case["session_id"], updates)
    revision_now, blocks_now, plan = _active_plan(case)
    assert _fits(case, revision_now)
    for block in blocks_now[1:]:
        unit, record = _entry(case, plan.id, block.id)
        assert unit["spoken_text"] == texts[block.id]
        assert texts[block.id] in record_markup(record)


def test_a_pause_only_edit_keeps_the_plan_current_with_the_new_block_hash(case):
    from pandrator.web.plans.speech_plan_context import block_hashes

    _planned_book(case)
    blocks = _active_plan(case)[1]
    narration = blocks[1]
    assert _text_edit(case, narration, narration.text).value["id"] == narration.id
    revision_now, blocks_now, plan = _active_plan(case)
    edited = blocks_now[1]
    case["services"]["generation"].update_segment(
        edited.id, edited.revision, {"silence_after_ms": 900}
    )
    revision_now, blocks_now, plan = _active_plan(case)
    assert _fits(case, revision_now)
    unit, _record = _entry(case, plan.id, edited.id)
    with case["services"]["database"].session() as session:
        hashes = block_hashes(session, revision_now, [edited.id])
    assert unit["source_hash"] == hashes[edited.id]


def test_an_edit_without_an_adopted_plan_writes_no_plan(case):
    blocks = _active_plan(case)[1]
    _text_edit(case, blocks[1], "Yet this reverse would be temporary.")
    with case["services"]["database"].session() as session:
        assert list(session.scalars(select(m.PerformancePlan))) == []


@contextmanager
def _model(side_effect):
    """The stand-in language model a job of analysis talks to."""
    with (
        patch(
            "pandrator.web.providers.provider_settings.build_llm_settings",
            return_value=(SimpleNamespace(provider_configs=[]), "local/test"),
        ),
        patch(
            "pandrator.logic.llm_handler.chat_completion_with_metadata",
            side_effect=side_effect,
        ) as completion,
    ):
        yield completion


def _analyse(case, plan):
    return plans.run_analysis(
        case["services"]["workflow_handlers"],
        {"session_id": case["session_id"], "performance_plan_id": plan["id"]},
        lambda *args: None,
        threading.Event(),
    )


def _claim(case, plan):
    response = case["post"]("/" + plan["id"] + "/claim", {"lease_seconds": 3600})
    assert response.status_code == 200, response.get_json()
    return response.get_json()


@contextmanager
def database_batch(case, batch_id):
    with case["services"]["database"].session() as session:
        yield session.get(m.PerformanceBatch, batch_id)


def _listing(case, query=""):
    """The list of plans, with the statements it took."""
    engine = case["services"]["database"].engine
    statements = []

    def seen(_connection, _cursor, statement, *_args):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", seen)
    try:
        response = case["client"].get(case["base"] + "?view=summary" + query)
    finally:
        event.remove(engine, "before_cursor_execute", seen)
    assert response.status_code == 200, response.get_json()
    return response.get_json(), statements


def test_a_list_of_plans_reads_the_revision_and_the_batches_once_for_all_of_them(case):
    for _ in range(2):
        adopt(case, create(case))
    _, few = _listing(case)
    for _ in range(8):
        adopt(case, create(case))
    with patch.object(plans, "plan_signature", wraps=plans.plan_signature) as signature:
        listing, many = _listing(case)
    assert len(listing["items"]) == 10
    assert signature.call_count == 1
    assert len(many) == len(few)
    assert not [text for text in many if "performance_batches.annotations_json" in text]
    newest = listing["items"][0]
    assert newest["status"] == "adopted" and newest["stale"] is False
    assert newest["total"] == 3 and newest["batches"][0]["unit_count"] == 3


def test_replaced_plans_are_listed_unless_the_request_leaves_them_out(case):
    for _ in range(3):
        adopt(case, create(case))
    whole, _ = _listing(case)
    assert [item["status"] for item in whole["items"]].count("superseded") == 2
    assert whole["superseded_count"] == 2
    current, _ = _listing(case, "&include_superseded=false")
    assert [item["status"] for item in current["items"]] == ["adopted"]
    assert current["superseded_count"] == 2
    refused = case["client"].get(case["base"] + "?include_superseded=maybe")
    assert refused.status_code == 422, refused.get_json()


def test_a_claim_reads_its_blocks_and_their_neighbours_not_the_whole_book(case):
    plan = create(case, mode="passive", batch_size=1)
    with patch.object(performance_entries, "units", wraps=performance_entries.units) as units:
        claimed = _claim(case, plan)
    assert units.call_args_list
    assert all(len(call.args) > 2 and call.args[2] for call in units.call_args_list)
    context = claimed["batch"]["items"][0]["context"]
    assert "Yet this defeat" in json.dumps(context)


def test_a_job_that_was_killed_leaves_a_batch_the_next_job_takes_back(case):
    plan = create(case, mode="passive", batch_size=1)
    database = case["services"]["database"]
    open_session = database.immediate_session
    dead = []

    def killed(**_kwargs):
        dead.append(True)
        raise KeyboardInterrupt

    def gone():
        # Nothing a dead process would have done reaches the database.
        if dead:
            raise KeyboardInterrupt
        return open_session()

    with _model(killed), patch.object(database, "immediate_session", side_effect=gone):
        with pytest.raises(KeyboardInterrupt):
            _analyse(case, plan)
    assert get(case, plan)["batches"][0]["status"] == "leased"
    with _model(_llm_response):
        assert _analyse(case, plan)["status"] == "ready_for_review"
    assert get(case, plan)["analysed_count"] == 3


def test_a_new_job_leaves_the_batch_an_assistant_holds(case):
    plan = create(case, mode="passive", batch_size=1)
    held = _claim(case, plan)
    with _model(_llm_response):
        with pytest.raises(ValueError, match="Other workers hold"):
            _analyse(case, plan)
    with database_batch(case, held["batch_id"]) as batch:
        assert batch.status == "leased" and batch.lease_token == held["lease_token"]


def test_an_edit_while_the_model_works_is_not_paid_for_twice(case):
    plan = create(case, mode="passive", batch_size=1)

    def edited(**kwargs):
        with case["services"]["database"].session() as session:
            revision = plan_blocks.block_by_id(session, case["segment_ids"][2]).revision
        case["services"]["generation"].update_segment(
            case["segment_ids"][2], revision, {"text": "The words are other ones now."}
        )
        return _llm_response(**kwargs)

    with _model(edited) as completion:
        with pytest.raises(RevisionConflict):
            _analyse(case, plan)
    assert completion.call_count == 1
    with case["services"]["database"].session() as session:
        assert {batch.status for batch in session.scalars(select(m.PerformanceBatch))} == {
            "pending"
        }


@pytest.mark.parametrize("reply", ["not JSON at all", '{"items": []}'])
def test_the_second_attempt_tells_the_model_what_was_wrong(case, reply):
    from pandrator.logic.llm_handler import ChatCompletionResult

    plan = create(case, mode="passive", batch_size=3)
    asked = []

    def first_wrong(**kwargs):
        asked.append(kwargs["messages"])
        if len(asked) == 1:
            return ChatCompletionResult(content=reply, model="local/test", usage={})
        return _llm_response(messages=kwargs["messages"][:2])

    with _model(first_wrong):
        assert _analyse(case, plan)["status"] == "ready_for_review"
    assert [message["role"] for message in asked[1]] == ["system", "user", "assistant", "user"]
    assert asked[1][2]["content"] == reply
    assert "not accepted" in asked[1][3]["content"]


@pytest.mark.parametrize(
    ("service", "model", "voice", "released"),
    [("kokoro", "kokoro", "af_heart", True), ("gemini", "gemini-2.5-flash-tts", "Kore", False)],
)
def test_a_run_of_a_speech_model_on_this_computer_lets_the_sentence_model_go(
    case, service, model, voice, released
):
    from pydub import AudioSegment

    from pandrator.web.providers.tts_providers import TtsCapabilities

    handlers = case["services"]["workflow_handlers"]
    started = case["services"]["generation"].start(
        case["session_id"],
        speech_plan_revision_id=case["revision_id"],
        run_override={"tts": {"service": service, "model": model, "voice": voice}},
    )
    with (
        patch.object(
            handlers.tts_providers,
            "synthesize",
            side_effect=lambda *_args, **_options: AudioSegment.silent(duration=20),
        ),
        patch.object(
            handlers.tts_providers, "synthesis_capabilities", return_value=TtsCapabilities()
        ),
        patch("pandrator.logic.sentence_segmenter.release_model") as release,
    ):
        handlers.run_generation(
            {"generation_run_id": started["id"]}, lambda *args: None, threading.Event()
        )
    assert release.called is released
