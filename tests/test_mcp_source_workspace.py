"""Explicit team source ingress through the MCP builders and real HTTP handlers."""

from __future__ import annotations

import asyncio
import socket
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from mcp import Client
from sqlalchemy import select

from pandrator.web.db import models as m
from pandrator_mcp.clients.application_sessions import ApplicationSessionMethods
from pandrator_mcp.clients.application_sources import ApplicationSourceMethods
from pandrator_mcp.context import McpRuntime
from pandrator_mcp.errors import PandratorMcpError
from pandrator_mcp.schemas.e2e import CreateTextSourceInput, ImportLocalSourceInput
from pandrator_mcp.schemas.sessions import ImportSourceUrlInput
from pandrator_mcp.server import build_server
from pandrator_mcp.tools import e2e
from pandrator_mcp.tools.sessions import import_source_url as import_source_url_tool
from tests.test_account_authentication_integration import case as case  # noqa: F401
from tests.test_evidence_access_routes import body, team
from tests.test_mcp_e2e import _runtime
from tests.test_purge_workspace_http import project

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Deny provider traffic while allowing asyncio's loopback self-pipe."""

    def loopback(address: Any) -> bool:
        # Windows asyncio uses a loopback socketpair for event-loop wakeups.
        # POSIX does not need this exemption, so preserve its hard network ban.
        return (
            sys.platform == "win32"
            and isinstance(address, tuple)
            and bool(address)
            and address[0] in _LOOPBACK_HOSTS
        )

    original_connect = socket.socket.connect
    original_create_connection = socket.create_connection

    def connect(sock: socket.socket, address: Any, *args: Any, **kwargs: Any) -> Any:
        if not loopback(address):
            raise AssertionError("Only synthetic loopback boundaries are permitted")
        return original_connect(sock, address, *args, **kwargs)

    def create_connection(address: Any, *args: Any, **kwargs: Any) -> Any:
        if not loopback(address):
            raise AssertionError("Only synthetic loopback boundaries are permitted")
        return original_create_connection(address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket, "create_connection", create_connection)


def fake_runtime(root: Path) -> tuple[McpRuntime, Any]:
    runtime, application = _runtime(root)
    return cast(McpRuntime, runtime), application


class SourceHttpClient(ApplicationSourceMethods, ApplicationSessionMethods):
    def __init__(self, client: Any, csrf: dict[str, str]):
        self.client, self.csrf = client, csrf
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def _request_json(self, path: str, **options: Any) -> dict[str, Any]:
        self.calls.append((path, options))
        headers = {**self.csrf, **options.get("extra_headers", {})}
        if options.get("idempotency_key"):
            headers["Idempotency-Key"] = options["idempotency_key"]
        if options.get("if_match_revision") is not None:
            headers["If-Match"] = str(options["if_match_revision"])
        values: dict[str, Any] = {}
        if "content_type" in options:
            values.update(data=options.get("body"), content_type=options["content_type"])
        elif options.get("body") is not None:
            values["json"] = options["body"]
        response = self.client.open(
            path,
            method=options.get("method", "GET"),
            query_string=options.get("parameters"),
            headers=headers,
            **values,
        )
        result = response.get_json()
        assert isinstance(result, dict)
        if response.status_code >= 400:
            raise PandratorMcpError("scope_denied", "Disposable source request denied.")
        return result

    def _request_binary_json(self, path: str, **options: Any) -> dict[str, Any]:
        return self._request_json(path, **options)


def test_text_source_team_scope_reaches_authenticated_http_and_preserves_secondary_role(
    case, monkeypatch
):
    u = team(case, monkeypatch)
    record = project(u.alice, u.ah, u.workspace_id)
    application = SourceHttpClient(u.alice, u.ah)
    runtime = cast(McpRuntime, SimpleNamespace(require_application=lambda: application))
    result = e2e.create_text_source(
        runtime,
        CreateTextSourceInput(
            session_id=record["id"],
            workspace_id=u.workspace_id,
            text="Shared team text",
            role="reference",
            filename="shared.txt",
            expected_session_revision=record["revision"],
            idempotency_key="mcp-team-source-text",
        ),
    ).result
    assert result["workspace_id"] == u.workspace_id
    with case.database.snapshot_session() as unit:
        asset = unit.get_one(m.SourceAsset, result["source_asset_id"])
        link = unit.get_one(m.SessionSource, result["attachment"]["id"])
        assert asset.workspace_id == u.workspace_id and link.role == "reference"
        assert len(list(unit.scalars(select(m.SessionSource)))) == 1
    shared = body(u.bob.get("/api/v1/sources", query_string={"workspace_id": u.workspace_id}))[
        "items"
    ]
    assert [x["id"] for x in shared] == [result["source_asset_id"]]
    assert [path for path, _ in application.calls][0] == f"/api/v1/sessions/{record['id']}"
    init = next(options for path, options in application.calls if path.endswith("/uploads/init"))
    assert init["body"]["workspace_id"] == u.workspace_id and "session_id" not in init["body"]


@pytest.mark.parametrize("tool", ["text", "local"])
def test_mismatched_team_destination_fails_before_discovery_or_local_file_io(
    tmp_path, monkeypatch, tool
):
    runtime, application = fake_runtime(tmp_path)
    application.get_session = lambda _sid: {"workspace_id": "actual-team"}

    def forbidden(*_args, **_kwargs):
        pytest.fail("Mismatched source destination reached data or local file IO")

    monkeypatch.setattr(application, "list_sources", forbidden)
    monkeypatch.setattr(e2e, "_named_source_root", forbidden)
    arguments = {
        "session_id": "session-1",
        "workspace_id": "other-team",
        "expected_session_revision": 1,
        "idempotency_key": "source-wrong-team",
    }
    with pytest.raises(PandratorMcpError) as rejected:
        if tool == "text":
            e2e.create_text_source(
                runtime, CreateTextSourceInput(text="Not published", **arguments)
            )
        else:
            e2e.import_local_source(
                runtime,
                ImportLocalSourceInput(root="downloads", relative_path="file.txt", **arguments),
            )
    assert rejected.value.code == "validation_error" and application.calls == []


def test_local_import_team_scope_is_forwarded_without_absolute_paths(tmp_path):
    source = tmp_path / "fixture.txt"
    source.write_bytes(b"Team local source")
    runtime, application = fake_runtime(tmp_path)
    discovery = []
    application.get_session = lambda _sid: {"workspace_id": "team"}
    application.list_sources = lambda **kwargs: discovery.append(kwargs) or {"items": []}
    result = e2e.import_local_source(
        runtime,
        ImportLocalSourceInput(
            session_id="session-1",
            workspace_id="team",
            root="downloads",
            relative_path=source.name,
            expected_session_revision=1,
            idempotency_key="team-local-source",
        ),
    ).result
    assert discovery == [{"workspace_id": "team"}]
    assert application.calls[0][0] == "initialize_upload"
    assert application.calls[0][1]["workspace_id"] == "team"
    assert application.uploaded == source.read_bytes() and result["workspace_id"] == "team"
    assert str(tmp_path) not in str(result)


def test_registered_mcp_source_tools_expose_optional_workspace_and_forward_it(tmp_path):
    runtime, application = fake_runtime(tmp_path)
    application.get_session = lambda _sid: {"workspace_id": "team"}
    application.list_sources = lambda **_kwargs: {"items": []}

    async def exercise():
        async with Client(build_server(runtime), mode="auto", raise_exceptions=True) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            for name in ("pandrator_create_text_source", "pandrator_import_local_source"):
                schema = tools[name].input_schema
                assert "workspace_id" in schema["properties"]
                assert "workspace_id" not in schema.get("required", [])
            result = await client.call_tool(
                "pandrator_create_text_source",
                {
                    "session_id": "session-1",
                    "workspace_id": "team",
                    "text": "Team source",
                    "expected_session_revision": 1,
                    "idempotency_key": "registered-team-source",
                },
            )
            assert not result.is_error

    asyncio.run(exercise())
    assert (
        next(values for name, values in application.calls if name == "initialize_upload")[
            "workspace_id"
        ]
        == "team"
    )


def test_url_import_tool_returns_the_queued_work_handle(tmp_path):
    runtime, application = fake_runtime(tmp_path)
    calls = []

    def import_url(session_id, *, url):
        calls.append((session_id, url))
        return {
            "id": "job-url-1",
            "kind": "source.download_url",
            "session_id": session_id,
            "status": "queued",
            "progress": 0.0,
            "progress_detail": "Queued",
        }

    application.import_source_url = import_url
    outcome = import_source_url_tool(
        runtime,
        ImportSourceUrlInput(session_id="session-1", url="https://example.com/watch?v=1"),
    )

    assert calls == [("session-1", "https://example.com/watch?v=1")]
    assert outcome.work.id == "job-url-1"
    assert outcome.work.state == "queued"
    assert outcome.result["work"]["id"] == "job-url-1"
    assert outcome.result["url"] == "https://example.com/watch?v=1"
    assert outcome.next_actions[0].tool == "pandrator_get_work"
    assert outcome.next_actions[0].arguments == {
        "work_type": "job",
        "work_id": "job-url-1",
        "wait_seconds": 45,
    }


def test_url_import_tool_calls_the_authenticated_route_through_the_client(case, monkeypatch):
    u = team(case, monkeypatch)
    # URL import needs an Administrator; the workspace owner has the role.
    record = project(u.owner, u.oh, u.workspace_id)
    application = SourceHttpClient(u.owner, u.oh)
    runtime = cast(McpRuntime, SimpleNamespace(require_application=lambda: application))
    url = "https://video.example.invalid/watch?v=fixture"
    outcome = import_source_url_tool(
        runtime, ImportSourceUrlInput(session_id=record["id"], url=url)
    )
    assert [path for path, _ in application.calls] == [
        f"/api/v1/sessions/{record['id']}/sources/url"
    ]
    assert application.calls[0][1]["body"] == {"url": url}
    assert outcome.work.id and outcome.work.state == "queued"
    assert outcome.result["kind"] == "source.download_url"


def test_url_import_tool_is_registered_with_the_source_write_scope(tmp_path):
    from pandrator_mcp.catalog import ACTION_CATALOG, RiskClass

    runtime, _application = fake_runtime(tmp_path)
    action = ACTION_CATALOG.get("pandrator_import_source_url")
    assert action.risk == RiskClass.WRITE
    assert action.required_scope == "app.write"
    assert action.downstream_operation_id == "downloadSourceUrl"
    assert action.method == "POST"
    assert action.path == "/api/v1/sessions/{sessionId}/sources/url"
    assert action.enabled and not action.requires_idempotency

    async def exercise():
        async with Client(build_server(runtime), mode="auto", raise_exceptions=True) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            schema = tools["pandrator_import_source_url"].input_schema
            assert set(schema["required"]) == {"session_id", "url"}
            assert schema["properties"]["url"]["minLength"] == 8
            assert schema["properties"]["url"]["maxLength"] == 4_096
            tool = tools["pandrator_import_source_url"]
            assert "yt-dlp" in tool.description
            assert "Administrator" in tool.description
            # Every accepted call queues another download, so it is not retried
            # blindly on transport failure.
            assert tool.annotations.idempotent_hint is False

    asyncio.run(exercise())
