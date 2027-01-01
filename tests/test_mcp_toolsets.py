"""A client can load only the tools for its work; the others say how to get them."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest
from mcp import Client
from starlette.testclient import TestClient

from pandrator_mcp.catalog import ACTION_CATALOG
from pandrator_mcp.context import build_runtime
from pandrator_mcp.host_config import render_host_config, render_http_host_config
from pandrator_mcp.http import build_http_app
from pandrator_mcp.renamed_tools import RENAMED
from pandrator_mcp.server import build_server
from pandrator_mcp.settings import McpSettings
from pandrator_mcp.toolsets import TOOLSETS, WORK, parse_toolsets


def _server(folder: Path, **choice):
    settings = McpSettings(target_name="local", configuration_path=folder / "targets.json")
    return build_server(build_runtime(settings), **choice)


def _ask(server, tool: str | None = None):
    async def ask():
        async with Client(server) as client:
            names = {item.name for item in (await client.list_tools()).tools}
            answer = await client.call_tool(tool, {}) if tool else None
            return names, answer.content[0].text if answer else "", client.instructions

    return asyncio.run(ask())


def test_every_tool_is_in_exactly_one_set() -> None:
    placed = [name for item in TOOLSETS.values() for name in item.tools]
    assert sorted(placed) == [action.name for action in ACTION_CATALOG.list()]


def test_the_choice_of_sets() -> None:
    assert parse_toolsets(None) == parse_toolsets("") == parse_toolsets("voices, all") == ()
    assert parse_toolsets("work") == WORK
    # The core opens projects and follows work, so every choice has it.
    assert parse_toolsets("Voices") == ("core", "voices")
    with pytest.raises(ValueError, match="no tool set 'voice'"):
        parse_toolsets("voice")


def test_a_tool_of_another_set_says_how_to_get_it(tmp_path) -> None:
    names, answer, instructions = _ask(_server(tmp_path, toolsets=WORK), "pandrator_create_voice")
    assert names == {name for item in WORK for name in TOOLSETS[item].tools}
    assert "tool_not_loaded" in answer
    assert "--toolsets core,passive,subtitles,speech,voices" in answer
    assert "voices: " in instructions and "passive: " not in instructions


def _successor(sentence: str) -> str:
    return re.match(r"pandrator_[a-z_]+", sentence).group()


def test_an_old_name_is_not_a_tool_and_its_successor_is() -> None:
    registered = {action.name for action in ACTION_CATALOG.list()}
    assert RENAMED
    for old, sentence in RENAMED.items():
        assert old not in registered, old
        assert _successor(sentence) in registered, sentence


def test_a_call_to_an_old_name_names_the_new_tool(tmp_path) -> None:
    server = _server(tmp_path)

    async def ask():
        async with Client(server) as client:
            offered = {item.name for item in (await client.list_tools()).tools}
            return offered, {old: await client.call_tool(old, {}) for old in RENAMED}

    offered, answers = asyncio.run(ask())
    assert not offered & set(RENAMED)
    for old, answer in answers.items():
        assert answer.is_error, old
        text = answer.content[0].text
        refusal, _ = json.JSONDecoder().raw_decode(text[text.index("{") :])
        assert refusal["code"] == "tool_renamed", old
        assert f"{old} is now {RENAMED[old]}" == refusal["message"]


def test_a_connection_that_may_only_read(tmp_path) -> None:
    names, answer, instructions = _ask(
        _server(tmp_path, read_only_tools=True), "pandrator_create_session"
    )
    assert names == {action.name for action in ACTION_CATALOG.list() if not action.mutating}
    assert "may only read" in answer and "may only read" in instructions


def test_the_environment_chooses_too(monkeypatch) -> None:
    monkeypatch.setenv("PANDRATOR_MCP_TOOLSETS", "sounds")
    monkeypatch.setenv("PANDRATOR_MCP_READ_ONLY", "1")
    settings = McpSettings(target_name="local")
    assert settings.toolsets == ("core", "sounds") and settings.read_only


def test_the_managed_service_has_both_lists_behind_one_token(tmp_path) -> None:
    runtime = build_runtime(
        McpSettings(target_name="local", configuration_path=tmp_path / "targets.json")
    )
    token = "t" * 48
    listing = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/list",
        "params": {
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
                "io.modelcontextprotocol/clientCapabilities": {},
            }
        },
    }
    headers = {
        "Host": "127.0.0.1:8099",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2026-07-28",
        "MCP-Method": "tools/list",
    }
    count = {}
    with TestClient(build_http_app(runtime, token=token)) as client:
        for path in ("/mcp", "/mcp/work"):
            assert client.post(path, json=listing, headers=headers).status_code == 401
            answer = client.post(
                path, json=listing, headers={**headers, "Authorization": f"Bearer {token}"}
            )
            assert answer.status_code == 200, answer.text
            count[path] = len(answer.json()["result"]["tools"])
    assert count["/mcp"] == len(ACTION_CATALOG.list())
    assert count["/mcp/work"] == sum(len(TOOLSETS[name].tools) for name in WORK)


def test_a_client_that_reads_every_tool_gets_those_for_the_work(tmp_path) -> None:
    def written(host, **options):
        return render_host_config(
            host, target="local", configuration_path=tmp_path / "targets.json", **options
        ).content

    assert '"--toolsets",\n        "work"' in written("opencode")
    # Said, since the program may hand on a choice from its own surroundings.
    assert '"--toolsets",\n        "all"' in written("opencode", toolsets="all")
    assert "--toolsets" not in written("claude-code")
    with pytest.raises(ValueError, match="no tool set"):
        written("codex", toolsets="everything")
    managed = {"endpoint": "http://127.0.0.1:8099/mcp", "bearer_token": "t" * 48}
    assert "8099/mcp/work" in render_http_host_config("opencode", **managed).content
    assert '8099/mcp"' in render_http_host_config("claude-code", **managed).content
