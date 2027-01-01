"""Every finished step names the next one that works."""

from __future__ import annotations

import asyncio
import socket
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from pandrator.web.jobs.jobs import Worker
from pandrator_mcp import next_steps
from pandrator_mcp.clients.connections import Connections
from pandrator_mcp.errors import PandratorMcpError
from pandrator_mcp.network_policy import TargetMode
from pandrator_mcp.server import build_server
from pandrator_mcp.targets import TargetProfile
from tests import test_mcp_dubbing_translation_input as dubbing
from tests.test_mcp_application_client import local_registry
from tests.test_mcp_dubbing_translation_input import (
    SOURCE,
    BridgeSession,
    _parse,
    _speech_stand_in,
)

# The real application behind the server, from the dubbing tests.
dub_app = dubbing.dub_app

# More calls than a walk from a source to a downloaded file may take.
LIMIT = 20


def _entries() -> list[Any]:
    return [
        next_steps.follow_work("job-1"),
        next_steps.follow_work("op-1", work_type="manager_operation", wait_seconds=0),
        next_steps.follow_generation_operation("job-1"),
        next_steps.export_plan("session-1", "run-1", audio_version_side="after"),
        next_steps.download("artifact-1"),
        next_steps.what_is_next("session-1"),
        next_steps.voice_in_catalog("voice-1", "workspace-1", reason="x"),
        next_steps.voice_in_catalog(None, None, reason="x"),
        next_steps.speech_plan_review("session-1", "revision-1"),
        *next_steps.transcription("transcription-1", "running"),
        *next_steps.transcription("transcription-1", "succeeded"),
        next_steps.plan_stage("session-1", "generate_audio"),
        *(
            next_steps.plan_project_export(
                "session-1",
                {
                    "workflow_kind": kind,
                    "stages": [{"key": "translate", "status": "completed"}],
                },
            )
            for kind in ("audiobook", "voiceover", "subtitles", "media_edit")
        ),
        *(
            action
            for kind, summary, state in (
                ("generation.run", {"generation_run_id": "run-1"}, "succeeded"),
                (
                    "workflow.continue",
                    {
                        "target_stage": "generate_audio",
                        "artifacts": [{"stage": "generate_audio", "generation_run_id": "run-1"}],
                    },
                    "succeeded",
                ),
                (
                    "workflow.continue",
                    {
                        "target_stage": "export",
                        "artifacts": [{"stage": "export", "artifact_ids": ["artifact-1"]}],
                    },
                    "succeeded",
                ),
                ("workflow.continue", {"target_stage": "translate", "artifacts": []}, "succeeded"),
                ("export.create", {"artifact_ids": ["artifact-1"]}, "succeeded"),
                ("generation.assemble", {"artifact_id": "artifact-1"}, "succeeded"),
                ("maintenance.session_purge_preview", {}, "succeeded"),
                ("voice.publish", {"voice_id": "voice-1"}, "succeeded"),
                ("speech.prepare", {"revision_id": "revision-1"}, "succeeded"),
                ("speech.performance", {"plan_id": "plan-1"}, "succeeded"),
                ("dubbing.translate", {}, "succeeded"),
                ("export.create", {}, "failed"),
            )
            for action in next_steps.after_work(
                {"id": "job-1", "kind": kind, "session_id": "session-1", "result_summary": summary},
                state,
            )
        ),
    ]


def test_every_suggestion_is_taken_by_its_tool(dub_app) -> None:
    server = build_server(dub_app.runtime)
    entries = _entries()
    assert len(entries) > 20
    for action in entries:
        tool = server._tool_manager.get_tool(action.tool)
        assert set(action.arguments) <= set(tool.parameters["properties"]), action
        tool.fn_metadata.validate_arguments(action.arguments)
        # The log of failed work is read at once; following work waits and leaves the log out.
        if action.arguments.get("include_events"):
            assert action.tool == "pandrator_get_work"
            assert "wait_seconds" not in action.arguments
        elif action.tool in {"pandrator_get_work", "pandrator_transcription_get"}:
            assert action.arguments["wait_seconds"] > 0


def test_an_event_loop_starts_behind_the_guard_as_on_windows(cut_off, monkeypatch) -> None:
    # Windows has no socketpair of its own: Python connects two over 127.0.0.1.
    stand_in = getattr(socket, "_fallback_socketpair", socket.socketpair)
    monkeypatch.setattr(socket, "socketpair", stand_in)

    async def nothing() -> None:
        return None

    asyncio.run(nothing())
    with socket.socket() as direct, pytest.raises(AssertionError, match="tried to reach"):
        direct.connect(("127.0.0.1", 9))


def test_a_published_voice_is_read_in_the_workspace_it_went_to() -> None:
    def after(**summary: Any) -> dict[str, Any]:
        work = {"id": "job-1", "kind": "voice.publish", "result_summary": summary}
        return next_steps.after_work(work, "succeeded")[0].arguments

    assert after(voice_id="voice-1", workspace_id="shared-1") == {
        "query": "voice-1",
        "kind": "managed",
        "workspace_id": "shared-1",
    }
    # An older program does not name it.
    assert after(voice_id="voice-1") == {"query": "voice-1", "kind": "managed"}


def test_the_open_step_comes_from_the_project_not_the_goal() -> None:
    def stage(key: str, status: str, **more: Any) -> dict[str, Any]:
        return {"key": key, "status": status, "included": True, "executable": True, **more}

    assert next_steps.open_stage({"sources": [], "stages": []}, "audiobook") == "import"
    book = {"sources": [{}], "stages": [stage("generate_audio", "ready")]}
    assert next_steps.open_stage(book, "audiobook") == "generate_audio"
    book["stages"][0]["status"] = "completed"
    assert next_steps.open_stage(book, "audiobook") == "export"
    subtitles = {
        "sources": [{}],
        "stages": [
            stage("transcribe", "completed"),
            stage("correct", "ready", included=False),
            stage("translate", "ready"),
        ],
    }
    assert next_steps.open_stage(subtitles, "subtitles") == "translate"


def test_translated_subtitles_are_exported_in_the_new_language() -> None:
    saved: dict[str, Any] = {"override": {}, "global": {}}

    class Application:
        def get_session_settings(self, _session_id: str, _section: str) -> dict[str, Any]:
            return saved

    def export(status: str) -> dict[str, Any]:
        workflow = {
            "workflow_kind": "subtitles",
            "stages": [{"key": "translate", "status": status}],
        }
        return next_steps.plan_project_export("session-1", workflow, Application()).arguments

    assert export("completed")["subtitle_selection"] == "translation"
    assert "subtitle_selection" not in export("ready")
    # Both languages, chosen by the person: the export keeps to that.
    saved["override"] = {"subtitle_selection": "dual"}
    assert "subtitle_selection" not in export("completed")


def test_a_refused_stage_names_the_one_before_it() -> None:
    book = [
        {"key": "clean_source", "status": "ready"},
        {"key": "prepare_text", "status": "missing"},
        {"key": "optimize_tts", "status": "ready", "included": False},
        {"key": "generate_audio", "status": "missing"},
        {"key": "export", "status": "missing"},
    ]

    class Application:
        def get_workflow(self, _session_id, *, summary=False):
            return {"workflow_kind": "audiobook", "sources": [{}], "stages": book}

    def missing(target: str) -> str:
        refused = PandratorMcpError(
            "workflow_conflict", f"Stage '{target}' is missing a required input artifact."
        )
        told = next_steps.missing_input(refused, Application(), "session-1", target)
        return told.next_actions[0].arguments["target_stage"]

    assert missing("prepare_text") == "clean_source"
    book[0]["status"] = "completed"
    assert missing("generate_audio") == "prepare_text"


def test_a_refused_export_says_what_is_missing() -> None:
    class Application:
        def get_workflow(self, _session_id, *, summary=False):
            return {
                "workflow_kind": "audiobook",
                "sources": [{}],
                "stages": [{"key": "generate_audio", "status": "ready"}],
            }

    refused = PandratorMcpError(
        "workflow_conflict", "Stage 'export' is missing a required input artifact."
    )
    told = next_steps.missing_input(refused, Application(), "session-1", "export")
    assert "generate_audio" in str(told)
    assert told.next_actions[0].arguments["target_stage"] == "generate_audio"


def test_a_refused_export_of_a_voiced_book_names_the_call_that_works() -> None:
    class Application:
        def get_workflow(self, _session_id, *, summary=False):
            return {
                "workflow_kind": "audiobook",
                "sources": [{}],
                "stages": [{"key": "generate_audio", "status": "completed"}],
            }

    def refused(**choice):
        error = PandratorMcpError(
            "workflow_conflict", "Stage 'export' is missing a required input artifact."
        )
        return next_steps.missing_input(error, Application(), "session-1", "export", **choice)

    (action,) = refused().next_actions
    assert action.tool == "pandrator_plan_workflow"
    assert action.arguments["current_recordings"] is True
    # Refused again although it asked for them: do not send it round in a circle.
    (action,) = refused(current_recordings=True).next_actions
    assert action.tool == "pandrator_recommend_next_steps"


@pytest.fixture
def cut_off(dub_app, monkeypatch):
    """Nothing here may reach a program running on this computer."""

    client = dub_app.runtime.application
    http = client.session.http
    # Downloads stream on a session of their own.
    client.connections = Connections(client.session, lambda: BridgeSession(http))
    client.binding = local_registry("http://127.0.0.1:9").bind("local")

    connect = socket.socket.connect

    def refuse(own, address):
        # On Windows an event loop makes its pair of sockets by connecting to itself.
        if "socketpair" in sys._getframe(1).f_code.co_name:
            return connect(own, address)
        raise AssertionError(f"The walk tried to reach {address}.")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    return dub_app


class _Walk:
    """An assistant that only follows next_actions and fills in what they ask for."""

    def __init__(self, app, client) -> None:
        self.app = app
        self.client = client
        self.calls: list[str] = []
        self.worker = Worker(
            app.extension["services"].jobs,
            "mcp-walk-worker",
            app.extension["workflow_handlers"].handlers(),
        )

    async def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(tool)
        assert len(self.calls) <= LIMIT, self.calls
        failed, payload = _parse(await self.client.call_tool(tool, arguments), tool)
        assert not failed, (tool, arguments, payload)
        return payload

    def fill(self, action: dict[str, Any], answer: dict[str, Any]) -> dict[str, Any]:
        arguments = dict(action["arguments"])
        consent = action.get("needs_your_users_consent") or []
        if consent:
            arguments["accepted_confirmations"] = [item["code"] for item in consent]
        if action["tool"] == "pandrator_submit_dispatch_batch":
            claim = answer["result"]
            columns = claim["batch"]["cue_columns"]
            arguments["result"] = {
                "kind": "translation",
                "items": [
                    {"cue_id": row[columns.index("cue_id")], "text": "Willkommen."}
                    for row in claim["batch"]["cue_rows"]
                ],
            }
            # Named beside the batch by many: it says nothing new, and does no harm.
            arguments["run_id"] = claim["run_id"]
        return arguments

    async def follow(self, answer: dict[str, Any]) -> list[str]:
        while True:
            actions = answer["next_actions"]
            result = answer.get("result") or {}
            assert actions, (
                self.calls,
                result.get("kind"),
                result.get("result_summary"),
                result.get("error"),
                result.get("status"),
            )
            action = actions[0]
            if action["tool"] == "pandrator_get_work":
                for _ in range(30):
                    if not self.worker.run_once():
                        break
            answer = await self.call(action["tool"], self.fill(action, answer))
            if (
                action["tool"] == "pandrator_download_artifact"
                and answer["result"]["state"] == "completed"
            ):
                return self.calls


def _approve_output(dub_app, root: Path, monkeypatch) -> None:
    profile = TargetProfile(
        name="local",
        mode=TargetMode.LOCAL_MANAGED,
        workspace=str(root),
        local_output_root=str(root),
    )
    monkeypatch.setattr(type(dub_app.runtime), "current_profile", lambda _self: profile)


async def _project(walk: _Walk, kind: str, **more: Any) -> str:
    created = await walk.call(
        "pandrator_create_session",
        {
            "name": f"Walk {kind}",
            "workflow_kind": kind,
            "source_language": "en",
            "idempotency_key": f"walk:{kind}:create",
            **more,
        },
    )
    return created["result"]["id"]


async def _voice(walk: _Walk, session_id: str, language: str) -> None:
    settings = await walk.call(
        "pandrator_get_session_settings", {"session_id": session_id, "section": "tts"}
    )
    await walk.call(
        "pandrator_configure_tts",
        {
            "session_id": session_id,
            "service_id": "fixture_tts",
            "model": "fixture-model",
            "voice": "Fixture Voice",
            "language": language,
            "expected_revision": settings["result"]["revision"],
            "idempotency_key": "walk:voice:0001",
        },
    )


@pytest.mark.parametrize("journey", ["audiobook", "subtitles", "dub"])
def test_a_journey_reaches_a_downloaded_file(
    cut_off, tmp_path: Path, monkeypatch, journey: str
) -> None:
    dub_app = cut_off
    _approve_output(dub_app, tmp_path, monkeypatch)

    async def run() -> list[str]:
        async with Client(
            build_server(dub_app.runtime), mode="auto", raise_exceptions=False
        ) as client:
            walk = _Walk(dub_app, client)
            if journey == "audiobook":
                session_id = await _project(walk, "audiobook")
                await walk.call(
                    "pandrator_create_text_source",
                    {
                        "session_id": session_id,
                        "filename": "walk.txt",
                        "text": "The tide comes in. The tide goes out.",
                        "expected_session_revision": 1,
                        "idempotency_key": "walk:text:0001",
                    },
                )
                await _voice(walk, session_id, "en")
                goal = "Make the audiobook"
            else:
                kind = "voiceover" if journey == "dub" else "subtitles"
                session_id = await _project(walk, kind, target_language="de")
                await walk.call(
                    "pandrator_import_subtitles",
                    {
                        "session_id": session_id,
                        "stage": "transcription",
                        "expected_revision": 0,
                        "srt_content": SOURCE,
                        "idempotency_key": "walk:import:0001",
                    },
                )
                if journey == "dub":
                    await _voice(walk, session_id, "de")
                goal = "Translate into German; translate the captions yourself"
            first = await walk.call(
                "pandrator_recommend_next_steps", {"session_id": session_id, "goal": goal}
            )
            return await walk.follow(first)

    with _speech_stand_in(dub_app.extension):
        calls = asyncio.run(run())
    assert calls[-1] == "pandrator_download_artifact"
