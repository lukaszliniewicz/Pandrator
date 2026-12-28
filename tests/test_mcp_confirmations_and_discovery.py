"""An assistant asks the person before costly or outward-facing plans."""

from __future__ import annotations

import asyncio
import json
import math
import re
import tempfile
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import requests
from mcp import Client

from pandrator.web.api import create_app
from pandrator.web.auth import BootstrapTokenStore
from pandrator_mcp.clients.application import ApplicationClient
from pandrator_mcp.context import build_runtime
from pandrator_mcp.credentials import CredentialResolver
from pandrator_mcp.server import build_server
from pandrator_mcp.settings import McpSettings
from tests.test_mcp_application_client import FakeResponse, local_registry
from tests.web_test_support import prepare_web_test_data_root

SEARCH_REQUESTS = (
    ("make an audiobook from a text file", "create_session"),
    ("create a new project", "create_session"),
    ("import a book file", "import_local_source"),
    ("turn text into speech", "plan_workflow"),
    ("generate narration audio", "plan_workflow"),
    ("run a plan", "execute_workflow_plan"),
    ("export m4b audiobook file", "plan_export_variant"),
    ("transcribe a video", "transcribe"),
    ("translate subtitles into German", "create_dispatch_run"),
    ("dub a video into another language", "plan_orchestrated_workflow"),
    ("why did the job fail", "get_work"),
    ("check progress of a job", "get_work"),
    ("find a sentence in the book", "list_generation_segments"),
    ("fix the pronunciation of a name", "create_pronunciation"),
    ("change the wording of one passage and record it again", "update_generation_segments"),
    ("choose a voice", "get_voice_catalog"),
    ("download the finished file", "download_artifact"),
    ("upload an srt file", "import_subtitles"),
)


class BridgeSession(requests.Session):
    """Carry application HTTP calls into a Flask test client in-process."""

    def __init__(self, http: object) -> None:
        super().__init__()
        self.http = http

    def get(self, url: str, **options: object) -> FakeResponse:
        return self.request("GET", url, **options)

    def request(
        self,
        method: str,
        url: str,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        params: object = None,
        **_options: object,
    ) -> FakeResponse:
        answer = self.http.open(  # type: ignore[attr-defined]
            urlsplit(url).path,
            method=method,
            data=data,
            headers=dict(headers or {}),
            query_string=params,
        )
        return FakeResponse(answer.status_code, body=answer.get_data())


@pytest.fixture
def confirmation_app(tmp_path: Path):
    paths = prepare_web_test_data_root(tmp_path / "data")
    tokens = BootstrapTokenStore()
    token = tokens.issue()
    app = create_app(data_root=paths.root, testing=True, bootstrap_tokens=tokens)
    http = app.test_client()
    csrf = http.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()[
        "csrf_token"
    ]
    client = ApplicationClient(
        local_registry("http://127.0.0.1:8097").bind("local"),
        CredentialResolver(()),
        session=BridgeSession(http),
        local_bootstrap=lambda _target, _session: csrf,
    )
    runtime = build_runtime(
        McpSettings(
            target_name="unconfigured",
            configuration_path=tmp_path / "missing.json",
        )
    )
    runtime.application = client
    runtime.startup_error = None
    services = app.extensions["pandrator"]["services"]
    try:
        yield SimpleNamespace(runtime=runtime, services=services)
    finally:
        services.close()


def _parse(result, name: str) -> tuple[bool, dict]:
    text = result.content[0].text
    prefix = f"Error executing tool {name}: "
    if result.is_error and text.startswith(prefix):
        text = text[len(prefix) :]
    return result.is_error, json.loads(text)


def test_the_plan_next_action_leaves_consent_open_until_the_person_agrees(
    confirmation_app,
):
    async def walk() -> None:
        async with Client(
            build_server(confirmation_app.runtime),
            mode="auto",
            raise_exceptions=False,
        ) as client:
            failed, payload = _parse(
                await client.call_tool(
                    "pandrator_create_session",
                    {
                        "name": "Agentic cleanup",
                        "workflow_kind": "audiobook",
                        "source_language": "en",
                        "idempotency_key": "confirm:create:1",
                    },
                ),
                "pandrator_create_session",
            )
            assert failed is False, payload
            session_id = payload["result"]["id"]
            failed, payload = _parse(
                await client.call_tool(
                    "pandrator_create_text_source",
                    {
                        "session_id": session_id,
                        "text": "A short document to clean.",
                        "expected_session_revision": 1,
                        "idempotency_key": "confirm:source:1",
                    },
                ),
                "pandrator_create_text_source",
            )
            assert failed is False, payload
            failed, payload = _parse(
                await client.call_tool(
                    "pandrator_plan_workflow",
                    {
                        "session_id": session_id,
                        "target_stage": "clean_source",
                        "overrides": {"source_cleaning": {"agentic": True}},
                    },
                ),
                "pandrator_plan_workflow",
            )
            assert failed is False, payload
            plan = payload["result"]
            assert set(plan["required_confirmations"]) >= {
                "external_provider",
                "estimated_cost_unknown",
            }
            action = payload["next_actions"][0]
            assert action["arguments"]["accepted_confirmations"] == []
            assert {item["code"] for item in action["needs_your_users_consent"]} >= {
                "external_provider",
                "estimated_cost_unknown",
            }
            assert all(
                item["message"] for item in action["needs_your_users_consent"]
            )
            assert "person" in action["reason"]

            refused_result = await client.call_tool(
                action["tool"], action["arguments"]
            )
            failed, failure = _parse(refused_result, action["tool"])
            assert failed is True
            assert failure["code"] == "confirmation_required"
            assert set(failure["details"]["required_confirmations"]) >= {
                "external_provider",
                "estimated_cost_unknown",
            }

            allowed = {
                **action["arguments"],
                "accepted_confirmations": plan["required_confirmations"],
                "idempotency_key": "confirm:execute:1",
            }
            failed, result = _parse(
                await client.call_tool(action["tool"], allowed), action["tool"]
            )
            assert failed is False, result
            assert result["work"]["id"]

    asyncio.run(walk())


def test_tool_search_finds_the_right_tool_for_most_common_requests() -> None:
    runtime = build_runtime(
        McpSettings(
            target_name="unconfigured",
            configuration_path=Path(tempfile.gettempdir()) / "missing-search.json",
        )
    )

    async def describe() -> tuple[str, list[tuple[str, list[str]]]]:
        server = build_server(runtime)
        async with Client(server, raise_exceptions=True) as client:
            tools = (await client.list_tools()).tools
            instructions = server.instructions
        return instructions, [
            (
                tool.name.removeprefix("pandrator_"),
                _words(
                    " ".join(
                        [
                            tool.name.removeprefix("pandrator_"),
                            tool.title or "",
                            tool.description or "",
                            " ".join(
                                (tool.input_schema or {}).get("properties", {})
                            ),
                        ]
                    )
                ),
            )
            for tool in tools
        ]

    def _words(text: str) -> list[str]:
        tokens = re.findall(r"[a-z0-9]+", text.lower().replace("_", " "))
        return [
            token[:-1] if token.endswith("s") and len(token) > 3 else token
            for token in tokens
        ]

    instructions, documents = asyncio.run(describe())
    assert instructions.startswith("Pandrator makes audiobooks from books and texts")
    first_paragraph = instructions.split("\n\n", 1)[0]
    assert 400 <= len(first_paragraph) <= 512
    assert "dubs videos" in first_paragraph
    assert "M4B" in first_paragraph

    total = len(documents)
    average = sum(len(words) for _, words in documents) / total
    frequencies: dict[str, int] = {}
    for _, words in documents:
        for token in set(words):
            frequencies[token] = frequencies.get(token, 0) + 1

    def search(query: str) -> list[str]:
        scored: list[tuple[float, str]] = []
        for name, words in documents:
            value = 0.0
            for token in _words(query):
                count = words.count(token)
                if count:
                    value += (
                        math.log(
                            1
                            + (total - frequencies[token] + 0.5)
                            / (frequencies[token] + 0.5)
                        )
                        * count
                        * 2.2
                        / (count + 1.2 * (0.25 + 0.75 * len(words) / average))
                    )
            scored.append((value, name))
        return [
            name
            for value, name in sorted(scored, key=lambda item: (-item[0], item[1]))
            if value > 0
        ]

    found = sum(
        expected in search(query)[:5] for query, expected in SEARCH_REQUESTS
    )
    assert found >= 10, f"only {found} of {len(SEARCH_REQUESTS)} found"
