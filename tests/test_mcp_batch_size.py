"""Batches of work as an assistant gets them, on a project of the real application."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import patch

from mcp import Client

from pandrator_mcp.server import build_server
from tests import test_mcp_next_steps as walks

cut_off = walks.cut_off
dub_app = walks.dub_app


def _captions(count: int) -> str:
    def at(ms: int) -> str:
        return f"{ms // 3_600_000:02}:{ms // 60_000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"

    return "\n".join(
        f"{n + 1}\n{at(n * 4000)} --> {at(n * 4000 + 3000)}\nThe train to platform {n} leaves.\n"
        for n in range(count)
    )


async def _run(walk: Any, session: str, kind: str, **more: Any) -> dict[str, Any]:
    return await walk.call(
        "pandrator_create_dispatch_run",
        {"session_id": session, "kind": kind, "idempotency_key": f"batch:run:{kind}", **more},
    )


def _tokens(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False)) // 4  # About four characters are a token.


def test_a_batch_of_captions_is_mostly_captions(cut_off) -> None:
    async def ask() -> None:
        async with Client(build_server(cut_off.runtime)) as client:
            walk = walks._Walk(cut_off, client)
            session = await walks._project(walk, "subtitles", target_language="de")
            await walk.call(
                "pandrator_import_subtitles",
                {
                    "session_id": session,
                    "stage": "transcription",
                    "expected_revision": 0,
                    "srt_content": _captions(120),
                    "idempotency_key": "batch:import:1",
                },
            )
            for kind, more, longest in (
                ("translation", {"target_language": "de"}, 2_600),
                ("correction", {}, 3_500),
            ):
                run = await _run(walk, session, kind, **more)
                first = run["next_actions"][0]
                claim = await walk.call(first["tool"], first["arguments"])
                batch = claim["result"]["batch"]
                assert len(batch["cue_rows"]) == 40
                assert _tokens(claim) < longest
                # For whoever still has the instructions.
                assert _tokens({**claim, "result": {**claim["result"], "manifest": None}}) < 1_050
                # The instructions speak of the form that is really sent.
                instructions = claim["result"]["manifest"]["instructions"]
                for absent in ("`batch.cues`", "`timing` object", "turn_id"):
                    assert absent not in instructions, absent
                assert batch["cue_columns"] == [
                    "cue_id",
                    "text",
                    "start_ms",
                    "end_ms",
                    "gap_from_previous_ms",
                ]
                assert claim["next_actions"][0]["tool"] == "pandrator_submit_dispatch_batch"

    asyncio.run(ask())


def test_two_workers_with_their_own_keys_get_two_batches(cut_off) -> None:
    async def ask() -> None:
        async with Client(build_server(cut_off.runtime)) as client:
            walk = walks._Walk(cut_off, client)
            session = await walks._project(walk, "subtitles", target_language="de")
            await walk.call(
                "pandrator_import_subtitles",
                {
                    "session_id": session,
                    "stage": "transcription",
                    "expected_revision": 0,
                    "srt_content": _captions(120),
                    "idempotency_key": "batch:import:2",
                },
            )
            run = await _run(
                walk,
                session,
                "translation",
                target_language="de",
                execution_mode="parallel",
                max_parallel_batches=2,
            )
            first = run["next_actions"][0]
            assert "Each worker needs an idempotency_key of its own" in first["reason"]
            key = first["arguments"]["idempotency_key"]
            claims = [
                await walk.call(first["tool"], {**first["arguments"], "idempotency_key": own})
                for own in (key, f"{key}:2", key)
            ]
            batches = [claim["result"]["batch_id"] for claim in claims]
            assert batches[0] != batches[1]
            assert batches[2] == batches[0]

    asyncio.run(ask())


def test_the_suggested_step_writes_the_result_that_a_full_disk_prevented(cut_off) -> None:
    async def ask() -> None:
        async with Client(build_server(cut_off.runtime)) as client:
            walk = walks._Walk(cut_off, client)
            session = await walks._project(walk, "subtitles", target_language="de")
            await walk.call(
                "pandrator_import_subtitles",
                {
                    "session_id": session,
                    "stage": "transcription",
                    "expected_revision": 0,
                    "srt_content": _captions(3),
                    "idempotency_key": "batch:import:3",
                },
            )
            run = await _run(walk, session, "translation", target_language="de")
            first = run["next_actions"][0]
            claim = await walk.call(first["tool"], first["arguments"])
            submit = claim["next_actions"][0]
            with patch.object(
                cut_off.extension["dispatch"],
                "_prepare_materialization",
                side_effect=OSError("No space left on device"),
            ):
                receipt = await walk.call(submit["tool"], walk.fill(submit, claim))
            assert receipt["result"]["run_status"] == "finalizing"
            run_id = receipt["result"]["run_id"]
            asked = await walk.call("pandrator_get_dispatch_run", {"run_id": run_id})
            for answer in (asked, receipt):
                assert [item["tool"] for item in answer["next_actions"]] == [
                    "pandrator_claim_dispatch_batch"
                ]
                assert "could not be written" in answer["next_actions"][0]["reason"]
            finish = receipt["next_actions"][0]
            finished = await walk.call(finish["tool"], finish["arguments"])
            assert finished["result"]["finalized"] is True
            assert finished["result"]["result_artifact_id"]
            assert finished["next_actions"][0]["tool"] == "pandrator_get_dispatch_run"

    asyncio.run(ask())
