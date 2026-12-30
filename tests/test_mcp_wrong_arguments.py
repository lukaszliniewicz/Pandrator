"""A wrong argument is answered with what would be right."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp import Client

import pandrator_mcp.server as adapter
from pandrator_mcp.errors import PandratorMcpError
from pandrator_mcp.schemas.common import is_private_setting_name
from pandrator_mcp.schemas.e2e import ConfigureTtsInput, TtsCatalogInput
from pandrator_mcp.schemas.generation import ListGenerationSegmentsInput
from pandrator_mcp.schemas.sessions import PatchSessionSettingsInput
from pandrator_mcp.schemas.transcription import LocalFileTranscriptionSource
from pandrator_mcp.tools.e2e import _naming_speech_services, configure_tts, tts_catalog
from tests.test_mcp_transcription_options import option_runtime


def _run(tmp_path: Path, work: Any) -> Any:
    runtime, _calls, application = option_runtime(tmp_path)

    async def main():
        server = adapter.build_server(runtime)
        async with Client(server, raise_exceptions=False) as client:
            return await work(client)

    return asyncio.run(main()), application


def test_every_tool_names_what_is_wrong(tmp_path: Path) -> None:
    async def work(client):
        wrong = []
        tools = (await client.list_tools()).tools
        for tool in tools:
            calls = [{"no_such_argument": 1}]
            if "idempotency_key" in tool.input_schema["properties"]:
                calls.append({"idempotency_key": "abcd"})
            for arguments in calls:
                result = await client.call_tool(tool.name, arguments)
                text = result.content[0].text
                # A refused value reads as the tool's own refusals do.
                text = text.removeprefix(f"Error executing tool {tool.name}: ")
                if not (result.is_error and text.startswith("{")):
                    wrong.append((tool.name, arguments, text[:120]))
                    continue
                failure = json.loads(text)
                named = [error["loc"][0] for error in failure["details"]["errors"]]
                if failure["code"] != "validation_error" or next(iter(arguments)) not in named:
                    wrong.append((tool.name, arguments, text[:200]))
        return wrong

    wrong, application = _run(tmp_path, work)
    assert wrong == []
    assert application.mock_calls == []


def test_every_retry_key_is_published_with_the_one_rule(tmp_path: Path) -> None:
    async def work(client):
        rules = set()
        for tool in (await client.list_tools()).tools:
            published = tool.input_schema["properties"].get("idempotency_key")
            # A public link's submission is reviewed under a UUID of its own.
            if published is None or tool.name == "pandrator_review_link_submission":
                continue
            string = next(
                (
                    item
                    for item in published.get("anyOf", [published])
                    if item.get("type") == "string"
                ),
                {},
            )
            rule = (string.get("minLength"), string.get("maxLength"), bool(string.get("pattern")))
            if rule != (8, 200, True):
                rules.add((tool.name, *rule))
        return rules

    rules, _application = _run(tmp_path, work)
    assert rules == set()


def test_a_near_miss_is_pointed_at(tmp_path: Path) -> None:
    async def work(client):
        return await client.call_tool("pandrator_list_sessions", {"limt": 5})

    result, _application = _run(tmp_path, work)
    failure = json.loads(result.content[0].text)
    assert "did you mean limit?" in failure["details"]["errors"][0]["msg"]
    assert "limit" in failure["details"]["accepted_arguments"]


def test_a_refused_value_deep_in_a_tool_still_has_a_reason(tmp_path: Path, monkeypatch) -> None:
    def broken(*_arguments):
        raise ValueError("a detail for the log")

    monkeypatch.setattr(adapter, "manager_status", broken)

    async def work(client):
        return await client.call_tool("pandrator_manager_status", {})

    result, _application = _run(tmp_path, work)
    text = result.content[0].text
    failure = json.loads(text[text.index("{") :])
    assert failure["code"] == "validation_error" and failure["request_id"]
    assert "detail for the log" not in result.content[0].text


def test_a_large_page_of_blocks_is_shortened_outside_the_review_view() -> None:
    assert ListGenerationSegmentsInput(session_id="s", limit=200).limit == 100
    assert ListGenerationSegmentsInput(session_id="s", limit=200, view="review").limit == 200


def test_old_names_of_a_file_are_still_taken() -> None:
    old = LocalFileTranscriptionSource(root="media", path="a.wav")
    new = LocalFileTranscriptionSource(root_name="media", relative_path="a.wav")
    assert old == new and new.relative_path == "a.wav"


def test_a_saved_speech_endpoint_can_be_chosen_and_a_refusal_names_the_key() -> None:
    assert not is_private_setting_name("openai_audio_endpoint")
    patch = {"session_id": "s", "expected_revision": 1, "idempotency_key": "patch:0001"}
    PatchSessionSettingsInput(section="tts", value={"openai_audio_endpoint": "custom"}, **patch)
    with pytest.raises(ValueError, match="refused: whisper_path"):
        PatchSessionSettingsInput(section="tts", value={"whisper_path": "x"}, **patch)


def test_a_speech_service_that_does_not_exist_is_named_with_those_that_do() -> None:
    class Application:
        def tts_catalog(self, **_scope):
            return {"services": [{"id": "kokoro"}, {"id": "xtts"}]}

    with pytest.raises(PandratorMcpError) as caught:
        with _naming_speech_services(Application(), "kokorro"):
            raise PandratorMcpError("not_found", "The Pandrator resource was not found.")
    assert str(caught.value) == (
        "There is no speech service called kokorro. The services are: kokoro, xtts."
    )


@pytest.mark.parametrize("tool", ["catalogue", "configure"])
def test_the_services_named_are_those_of_the_place_asked_about(tool) -> None:
    asked: list[dict] = []

    class Application:
        def get_session_settings(self, *_args):
            return {}

        def tts_catalog(self, **scope):
            if scope.get("service_id"):
                raise PandratorMcpError("not_found", "The Pandrator resource was not found.")
            asked.append(scope)
            return {"services": [{"id": "kokoro"}]}

    runtime = SimpleNamespace(require_application=lambda: Application())
    with pytest.raises(PandratorMcpError, match="The services are: kokoro"):
        if tool == "catalogue":
            tts_catalog(
                runtime,
                TtsCatalogInput(
                    service_id="kokorro", workspace_id="shared-1", session_id="session-1"
                ),
            )
        else:
            configure_tts(
                runtime,
                ConfigureTtsInput(
                    session_id="session-1",
                    service_id="kokorro",
                    expected_revision=1,
                    voice="alba",
                    idempotency_key="configure:0001",
                ),
            )
    place = {"session_id": "session-1"}
    if tool == "catalogue":
        place["workspace_id"] = "shared-1"
    assert (
        asked
        and {
            key: value for key, value in asked[-1].items() if key in ("workspace_id", "session_id")
        }
        == place
    )
