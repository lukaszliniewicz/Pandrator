"""Short default answers, and receipts that name the chosen take."""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from pandrator.web.generation import generation_segment_reads as reads
from pandrator_mcp.schemas import ListGenerationSegmentsInput, VoiceCatalogInput
from pandrator_mcp.schemas.generation import SelectTakeInput, UpdateGenerationSegmentsInput
from pandrator_mcp.tools.generation import (
    list_generation_segments,
    select_take,
    update_generation_segments,
)
from tests import test_mcp_next_steps as walks
from tests.test_mcp_next_steps import _project, _speech_stand_in, _voice, _Walk

# The real application behind the server, cut off from this computer.
cut_off = walks.cut_off
dub_app = walks.dub_app


def _segment_from_the_service() -> dict:
    take = SimpleNamespace(
        id="take-2",
        generation_run_id="run-1",
        artifact_id="artifact-2",
        parent_take_id=None,
        kind="generated",
        status="completed",
        duration_ms=900,
        is_active=True,
        revision=1,
        created_at=datetime(2027, 1, 1),
    )
    block = SimpleNamespace(
        id="segment-1",
        plan_revision_id="plan-1",
        ordinal=0,
        node_kind="paragraph",
        paragraph_break_after=False,
        speaker=None,
        alignment_group=None,
        text="Tide.",
        source_segment_ids_json=[],
        speech_block_provenance_json={},
        optimized_text=None,
        speech_plan_json={},
        optimization_status="none",
        optimization_reviewed=False,
        optimization_model=None,
        voice_id=None,
        voice=None,
        language="en",
        silence_after_ms=None,
        marked=True,
        removed=False,
        status="completed",
        revision=3,
    )
    payload = reads.updated_segment_payload(block)
    payload["takes"] = [
        reads._take_payload(
            take, None, audio_settings={}, allow_assembly_silences=False, is_current=True
        )
    ]
    payload["audio_reuse_reason"] = "reusable"
    return payload


class _Application:
    def __init__(self) -> None:
        self.asked: dict = {}

    def list_generation_segments(self, _session_id, **options):
        self.asked = options
        return {"items": [_segment_from_the_service()]}

    def select_generation_take(self, segment_id, take_id, **_more):
        # What WorkspaceService.select_take answers.
        return {"id": segment_id, "active_take_id": take_id, "revision": 4}

    def update_generation_segments(self, _session_id, **_more):
        block = _segment_from_the_service()
        block.pop("takes")
        return {"items": [block]}


@pytest.fixture
def runtime():
    application = _Application()
    return SimpleNamespace(require_application=lambda: application), application


def test_the_receipt_of_a_chosen_take_names_it(runtime) -> None:
    outcome = select_take(
        runtime[0],
        SelectTakeInput(
            segment_id="segment-1",
            take_id="take-2",
            expected_revision=3,
            idempotency_key="take:0001",
        ),
    )
    assert outcome.result == {"id": "segment-1", "revision": 4, "active_take_id": "take-2"}


def test_an_update_receipt_claims_nothing_about_takes(runtime) -> None:
    outcome = update_generation_segments(
        runtime[0],
        UpdateGenerationSegmentsInput(
            session_id="session-1",
            idempotency_key="edit:0001",
            updates=[{"id": "segment-1", "revision": 2, "changes": {"text": "Tide."}}],
        ),
    )
    [receipt] = outcome.result["items"]
    assert receipt["revision"] == 3 and receipt["marked"] is True
    assert not {"takes", "selected_take_id", "start_ms"} & set(receipt)


def test_the_full_view_passes_on_what_the_server_sends(runtime) -> None:
    result = list_generation_segments(
        runtime[0], ListGenerationSegmentsInput(session_id="session-1", view="full")
    )
    block = result["items"][0]
    assert block["marked"] is True and block["audio_reuse_reason"] == "reusable"
    assert block["passage_structure"] is not None
    assert block["takes"][0]["is_active"] is True and block["takes"][0]["kind"] == "generated"
    assert not {"selected_take_id", "start_ms", "end_ms"} & set(block)
    assert "take_number" not in block["takes"][0]


def test_lists_are_short_unless_more_is_asked_for(runtime) -> None:
    arguments = ListGenerationSegmentsInput(session_id="session-1")
    assert (arguments.view, arguments.limit) == ("compact", 25)
    list_generation_segments(runtime[0], arguments)
    assert runtime[1].asked["view"] == "compact" and runtime[1].asked["limit"] == 25
    assert VoiceCatalogInput().view == "compact"


def test_choose_a_take_list_and_see_it(cut_off, capsys) -> None:
    """Through the real service, with the size of 50 blocks printed."""

    import asyncio

    from mcp import Client

    from pandrator_mcp.server import build_server

    async def run() -> None:
        async with Client(
            build_server(cut_off.runtime), mode="auto", raise_exceptions=False
        ) as client:
            walk = _Walk(cut_off, client)
            session_id = await _project(walk, "audiobook")
            sentence = "The tide comes in over the flat sands and goes out again at dusk."
            await walk.call(
                "pandrator_create_text_source",
                {
                    "session_id": session_id,
                    "filename": "walk.txt",
                    "text": "\n\n".join(f"{sentence} Number {n}." for n in range(60)),
                    "expected_session_revision": 1,
                    "idempotency_key": "size:text:0001",
                },
            )
            await _voice(walk, session_id, "en")
            planned = await walk.call(
                "pandrator_plan_workflow",
                {
                    "session_id": session_id,
                    "target_stage": "generate_audio",
                },
            )
            await walk.call(
                planned["next_actions"][0]["tool"], walk.fill(planned["next_actions"][0], planned)
            )
            for _ in range(30):
                if not walk.worker.run_once():
                    break
            walk.calls.clear()
            sizes = {}
            for name, more in (
                ("default", {}),
                ("compact 50", {"limit": 50}),
                ("full 50", {"view": "full", "limit": 50}),
            ):
                answer = await walk.call(
                    "pandrator_list_generation_segments", {"session_id": session_id, **more}
                )
                sizes[name] = (
                    len(answer["result"]["items"]),
                    len(json.dumps(answer, ensure_ascii=False, separators=(",", ":"))),
                )
            with capsys.disabled():
                print("\nSIZES", sizes)
            rows = (
                await walk.call("pandrator_list_generation_segments", {"session_id": session_id})
            )["result"]["items"]
            block = rows[0]
            take = block["effective_take"]["id"]
            chosen = await walk.call(
                "pandrator_select_take",
                {
                    "segment_id": block["id"],
                    "take_id": take,
                    "expected_revision": block["revision"],
                    "idempotency_key": "size:take:0001",
                },
            )
            assert chosen["result"]["active_take_id"] == take
            again = (
                await walk.call(
                    "pandrator_list_generation_segments",
                    {"session_id": session_id, "segment_ids": [block["id"]]},
                )
            )["result"]["items"][0]
            assert again["active_take_id"] == again["effective_take"]["id"] == take
            assert again["revision"] == chosen["result"]["revision"]

    with _speech_stand_in(cut_off.extension):
        asyncio.run(run())
