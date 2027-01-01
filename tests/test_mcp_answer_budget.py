"""What a question costs an assistant that asks it without arguments, on a library in use."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from mcp import Client

from pandrator.web.db.models import (
    Artifact,
    AudioTake,
    GenerationRun,
    GenerationSegment,
    PronunciationEntry,
    SessionSource,
    SourceAsset,
    Voice,
    VoiceSample,
)
from pandrator.web.projects.identity import session_project
from pandrator_mcp.server import build_server
from tests import test_mcp_next_steps as walks

# The real application behind the server, cut off from this computer.
cut_off = walks.cut_off
dub_app = walks.dub_app

PASSAGES = 500


def _fill(app: Any, client: Any) -> SimpleNamespace:
    """A book of 500 recorded passages in a library of 60 projects and 300 voices."""

    services = app.extension["services"]
    book = [services.sessions.create(f"Project {n}", workflow_kind="audiobook") for n in range(60)][
        -1
    ].id
    client._request_json(
        f"/api/v1/sessions/{book}/generation-plan",
        method="POST",
        body={
            "segments": [
                {"text": f"Passage {n} says what it has to say, and no more than that."}
                for n in range(PASSAGES)
            ]
        },
    )
    with app.extension["database"].session() as session:
        segments = session.query(GenerationSegment).order_by(GenerationSegment.ordinal).all()
        run = GenerationRun(
            session_id=book, plan_revision_id=segments[0].plan_revision_id, status="completed"
        )
        session.add(run)
        session.flush()
        project = session_project(session, book)
        owner = {"workspace_id": project.workspace_id}
        place = {**owner, "project_id": project.id, "session_id": book}
        for number, segment in enumerate(segments):
            sound = Artifact(
                **place,
                kind="wav",
                role="generation_take",
                relative_path=f"sessions/{book}/takes/{number}.wav",
                size_bytes=48_000,
                metadata_json={"generation_audio_identity": {"text": "x" * 64}, "number": number},
            )
            session.add(sound)
            session.flush()
            session.add(
                AudioTake(
                    generation_segment_id=segment.id,
                    generation_run_id=run.id,
                    artifact_id=sound.id,
                    status="completed",
                    duration_ms=2_000,
                    is_active=True,
                )
            )
        for number in range(120):
            text = Artifact(
                **place,
                kind="text",
                role="source",
                relative_path=f"sessions/{book}/sources/chapter-{number}.txt",
                size_bytes=20_000,
                metadata_json={"original_name": f"Chapter {number}.txt"},
            )
            session.add(text)
            session.flush()
            source = SourceAsset(
                **owner, artifact_id=text.id, display_name=f"Chapter {number}.txt", kind="text"
            )
            session.add(source)
            session.flush()
            session.add(SessionSource(session_id=book, source_asset_id=source.id))
        for number in range(150):
            session.add(
                PronunciationEntry(
                    **owner,
                    source_form=f"Name{number}",
                    normalized_form=f"name{number}",
                    phonetic=f"naym {number}",
                )
            )
        for number in range(300):
            voice = Voice(
                **owner,
                name=f"Reader {number}",
                language="en",
                description="A calm voice for long books, recorded in a quiet room.",
                metadata_json={"gender": "female", "age": "adult", "tags": ["calm", "narration"]},
            )
            session.add(voice)
            session.flush()
            sample = Artifact(
                **owner,
                kind="wav",
                role="voice_sample",
                relative_path=f"voices/{number}.wav",
                size_bytes=9,
            )
            session.add(sample)
            session.flush()
            session.add(
                VoiceSample(
                    **owner,
                    voice_id=voice.id,
                    artifact_id=sample.id,
                    transcript="A sentence that was read aloud.",
                )
            )
        session.commit()
        run_id = run.id
        voice_id = voice.id
    jobs = [services.jobs.enqueue("noop", {}, session_id=book).id for _ in range(60)]
    return SimpleNamespace(
        session_id=book, generation_run_id=run_id, voice_id=voice_id, work_id=jobs[0]
    )


#: About four characters are a token. What a list shows is the reason where it needs more.
_BUDGET = 2_500
_LONGER = {
    "pandrator_get_voice_catalog": 3_500,
    "pandrator_list_generation_segments": 4_600,
    "pandrator_sound_catalogue": 3_600,
}
#: Clients cut an answer off, or refuse it, somewhere above this.
_LONGEST = 25_000


def _tokens(answer) -> int:
    return sum(len(getattr(block, "text", "")) for block in answer.content) // 4


def _reading_tools(server) -> list:
    return [
        tool
        for tool in server._tool_manager.list_tools()
        if tool.annotations and tool.annotations.read_only_hint
    ]


def test_an_answer_nobody_asked_to_be_long_is_short(cut_off) -> None:
    ids = _fill(cut_off, cut_off.runtime.application)
    server = build_server(cut_off.runtime)
    given = {"project_id": ids.session_id, **vars(ids)}
    asked: list[str] = []
    too_long: dict[str, int] = {}
    much_too_long: dict[str, int] = {}
    silent: list[str] = []

    async def ask() -> None:
        async with Client(server) as client:
            for tool in _reading_tools(server):
                needed = tool.parameters.get("required", [])
                if any(name not in given for name in needed):
                    continue
                arguments = {name: given[name] for name in needed}
                answer = await client.call_tool(tool.name, arguments)
                if answer.is_error:
                    continue
                asked.append(tool.name)
                if (size := _tokens(answer)) > _LONGER.get(tool.name, _BUDGET):
                    too_long[tool.name] = size
                result = (answer.structured_content or {}).get("result") or {}
                limit = tool.parameters["properties"].get("limit", {})
                if len(result.get("items") or []) >= limit.get("default", 10**9) and not (
                    result.get("truncated")
                    or result.get("next_offset")
                    or result.get("next_cursor")
                ):
                    silent.append(tool.name)
                if "maximum" in limit:
                    whole = await client.call_tool(
                        tool.name, {**arguments, "limit": limit["maximum"]}
                    )
                    assert not whole.is_error, (tool.name, whole.content)
                    if (size := _tokens(whole)) > _LONGEST:
                        much_too_long[tool.name] = size

    asyncio.run(ask())

    assert len(asked) > 30, asked
    assert too_long == {}
    # A list that was cut says so, or names the place where it goes on.
    assert silent == []
    assert much_too_long == {}


def test_a_plan_says_what_runs_and_little_else(cut_off) -> None:
    ids = _fill(cut_off, cut_off.runtime.application)
    server = build_server(cut_off.runtime)

    async def ask() -> None:
        async with Client(server) as client:
            answer = await client.call_tool(
                "pandrator_plan_workflow",
                {
                    "session_id": ids.session_id,
                    "target_stage": "export",
                    "generation_run_id": ids.generation_run_id,
                },
            )
        assert not answer.is_error, answer.content
        assert _tokens(answer) < 750
        plan = answer.structured_content["result"]
        assert [step["stage"] for step in plan["ordered_steps"]] == ["assemble_audio", "export"]
        # Nobody chose a kind of export here, so the project's own holds.
        assert "export_mode" not in plan["settings"].get("chosen", {})

    asyncio.run(ask())


def test_what_was_left_out_comes_when_it_is_named(cut_off) -> None:
    server = build_server(cut_off.runtime)

    async def ask(name: str, **arguments) -> tuple[dict, int]:
        async with Client(server) as client:
            answer = await client.call_tool(name, arguments)
            assert not answer.is_error, answer.content
            return answer.structured_content["result"], _tokens(answer)

    async def run() -> None:
        services, _ = await ask("pandrator_get_voice_capabilities")
        service = max(services["services"], key=lambda item: item["models"])
        models, size = await ask(
            "pandrator_get_voice_capabilities", service_id=service["service_id"]
        )
        assert len(models["models"]) == service["models"]
        assert size < _LONGEST
        model, _ = await ask(
            "pandrator_get_voice_capabilities",
            service_id=service["service_id"],
            model=models["models"][0]["model"],
        )
        assert "modes" in model["models"][0]

        speech, _ = await ask("pandrator_get_audio_cpp_catalogue", category="tts")
        assert speech["items"][0]["id"]
        assert speech["items"][0]["family"] in speech["families"]
        whole, size = await ask(
            "pandrator_get_audio_cpp_catalogue",
            family=speech["items"][0]["family"],
            detail="full",
        )
        assert "request_parameters" in whole["items"][0]
        assert size < _LONGEST

        sounds, _ = await ask("pandrator_sound_catalogue")
        chosen, _ = await ask("pandrator_sound_catalogue", model_id=sounds["models"][0]["id"])
        assert chosen["models"][0]["parameters"]

    asyncio.run(run())
