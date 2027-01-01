"""An assistant finds a passage by its words, changes it and voices just that one."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from mcp import Client

from pandrator.web.db.models import GenerationSegment
from pandrator_mcp.schemas import RegenerateSegmentsInput
from pandrator_mcp.server import build_server
from tests import test_mcp_answer_budget as library

# The real application behind the server, cut off from this computer.
cut_off = library.cut_off
dub_app = library.dub_app

LIST = "pandrator_list_generation_segments"


def test_a_passage_is_found_changed_and_voiced_without_reading_the_book(cut_off) -> None:
    book = library._fill(cut_off, cut_off.runtime.application).session_id
    with cut_off.extension["database"].session() as session:
        for segment in session.query(GenerationSegment).filter(GenerationSegment.ordinal == 7):
            segment.text = "The lighthouse had 1,204 steps. Nobody climbed them twice."
            segment.optimized_text = segment.text.replace(
                "1,204", "one thousand two hundred and four"
            )
        session.commit()
    server = build_server(cut_off.runtime)

    async def walk() -> None:
        async with Client(server) as client:

            async def call(name: str, **arguments: Any) -> dict[str, Any]:
                answer = await client.call_tool(name, {"session_id": book, **arguments})
                assert not answer.is_error, answer.content
                return answer.structured_content

            found = (await call(LIST, search="LIGHTHOUSE"))["result"]
            assert found["total"] == 1 and found["next_cursor"] is None
            (passage,) = found["items"]
            assert passage["ordinal"] == 7 and "1,204 steps" in passage["text"]
            assert "two hundred and four" in passage["optimized_text"]
            assert len(json.dumps(found)) < 900

            whole_plan = (await call(LIST, search="LIGHTHOUSE", operation="full"))["result"]
            assert whole_plan["total"] == 1 and "operation_json" in whole_plan

            many = (await call(LIST, search="Passage 32", limit=5))["result"]
            assert many["total"] == 11 and len(many["items"]) == 5 and many["next_cursor"]
            whole = (await call(LIST, search="Passage 32", whole_word=True))["result"]
            assert [item["ordinal"] for item in whole["items"]] == [32]
            assert not (await call(LIST, search="lighthouse", match_case=True, whole_word=True))[
                "result"
            ].get("hint")
            capitals = (await call(LIST, search="LIGHTHOUSE", match_case=True))["result"]
            assert capitals["items"] == [] and capitals["total"] == 0

            nothing = (await call(LIST, search="two hundred and four"))["result"]
            assert nothing["items"] == [] and "spoken" in nothing["hint"]
            spoken = (await call(LIST, search="two hundred and four", text_field="spoken"))[
                "result"
            ]
            assert [item["id"] for item in spoken["items"]] == [passage["id"]]

            edited = await call(
                "pandrator_update_generation_segments",
                idempotency_key="find:edit:0001",
                updates=[
                    {
                        "id": passage["id"],
                        "revision": passage["revision"],
                        "changes": {"text": "The lighthouse had 1,205 steps."},
                    }
                ],
            )
            new = edited["result"]["items"][0]["id"]
            look, voice, *_rest = edited["next_actions"]
            assert (look["tool"], look["arguments"]["segment_ids"]) == (LIST, [new])
            assert voice["tool"] == "pandrator_regenerate_segments" and "costs" in voice["reason"]
            taken = RegenerateSegmentsInput.model_validate(voice["arguments"])
            assert taken.segment_ids == [new] and taken.session_id == book
            again = (await call(LIST, **{**look["arguments"], "view": "compact"}))["result"]
            assert [item["text"] for item in again["items"]] == ["The lighthouse had 1,205 steps."]

            # A pause changes nothing that is spoken.
            paused = await call(
                "pandrator_update_generation_segments",
                idempotency_key="find:pause:0001",
                updates=[
                    {
                        "id": many["items"][0]["id"],
                        "revision": 1,
                        "changes": {"silence_after_ms": 900},
                    }
                ],
            )
            assert [step["tool"] for step in paused["next_actions"]] == [LIST]

    asyncio.run(walk())


def test_how_to_search_needs_words_to_search_for(cut_off) -> None:
    server = build_server(cut_off.runtime)

    async def ask() -> None:
        async with Client(server) as client:
            for arguments in ({"text_field": "spoken"}, {"search": "  "}):
                answer = await client.call_tool(LIST, {"session_id": "x", **arguments})
                assert answer.is_error
                assert "search" in str(answer.content)

    asyncio.run(ask())
