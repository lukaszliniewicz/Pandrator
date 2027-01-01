"""What a client is told about each tool, and how much of it there is."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from pathlib import Path

import pytest
from mcp import Client

from pandrator_mcp.catalog import ACTION_CATALOG
from pandrator_mcp.context import build_runtime
from pandrator_mcp.server import build_server
from pandrator_mcp.settings import McpSettings
from pandrator_mcp.tool_notes import DESTRUCTIVE
from pandrator_mcp.toolsets import WORK

#: Characters of the whole list as a client gets it. About 4.3 of them are one token.
#: Raise a ceiling only for something that saves an assistant more than it costs each one
#: that reads the list.
CEILING = {"all": 280_000, "work": 150_000}


def _tools(folder: Path, **choice) -> list[dict]:
    settings = McpSettings(target_name="local", configuration_path=folder / "targets.json")

    async def ask():
        async with Client(build_server(build_runtime(settings), **choice)) as client:
            return (await client.list_tools()).tools

    return [
        tool.model_dump(mode="json", by_alias=True, exclude_none=True)
        for tool in asyncio.run(ask())
    ]


@pytest.fixture(scope="module")
def tools(tmp_path_factory) -> dict[str, dict]:
    return {tool["name"]: tool for tool in _tools(tmp_path_factory.mktemp("mcp"))}


def test_every_tool_has_a_description_of_its_own(tools) -> None:
    texts = {name: " ".join(tool["description"].split()) for name, tool in tools.items()}
    titles = {name: str(tool.get("title") or "") for name, tool in tools.items()}
    assert [name for name, text in texts.items() if len(text) < 25] == []
    assert [
        name for name, text in texts.items() if text.rstrip(".").lower() == titles[name].lower()
    ] == []
    assert [text for text, count in Counter(texts.values()).items() if count > 1] == []


def test_a_client_knows_which_tools_only_read_and_which_take_something_away(tools) -> None:
    changing = {action.name for action in ACTION_CATALOG.list() if action.mutating}
    marks = {name: tool["annotations"] for name, tool in tools.items()}
    assert {name for name, mark in marks.items() if not mark["readOnlyHint"]} == changing
    assert {name for name, mark in marks.items() if mark.get("destructiveHint")} == DESTRUCTIVE
    # A name that says so is on the list, or it is written here why it is not.
    harmless = {
        "pandrator_preview_session_deletion",  # Only counts what would go.
        "pandrator_trash_session",  # Comes back with restore_session.
        "pandrator_archive_workspace",  # Comes back with restore_workspace.
        "pandrator_cancel_translation_project_operation",  # What is done stays.
        "pandrator_transcription_cancel",
        "pandrator_terminate_dispatch_run",  # Accepted batches stay readable.
        "pandrator_revoke_workspace_invitation",  # Nobody has used it yet.
    }
    words = ("delete", "remove", "revoke", "cancel", "terminate", "trash", "archive", "unpublish")
    named = {
        name
        for name in tools
        if any(word in name for word in words) and not name.endswith("_trash_policy")
    }
    assert named - DESTRUCTIVE - harmless == set()


def test_shared_fields_say_what_they_want(tools) -> None:
    missing = [
        f"{name}.{field}"
        for name, tool in tools.items()
        for field, schema in tool["inputSchema"].get("properties", {}).items()
        if field in {"expected_revision", "idempotency_key", "lease_token", "segment_ids", "cursor"}
        and not schema.get("description")
    ]
    assert missing == []


def test_the_list_of_tools_stays_within_its_size(tools, tmp_path) -> None:
    def size(items) -> int:
        return sum(
            len(json.dumps(item, ensure_ascii=False, separators=(",", ":"))) for item in items
        )

    sizes = {"all": size(tools.values()), "work": size(_tools(tmp_path, toolsets=WORK))}
    assert {name: found for name, found in sizes.items() if found > CEILING[name]} == {}
