"""One line connects an assistant; the page then says which have called."""

from __future__ import annotations

import json
import shlex
import socket
import sys
import threading
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import select

from pandrator.web.accounts import assistant_calls
from pandrator.web.accounts.assistant_calls import HEADER, parse_assistant
from pandrator.web.accounts.auth import ALL_SCOPES
from pandrator.web.accounts.auth_contracts import USER_BROWSER_SCOPES
from pandrator.web.accounts.auth_models import UserCredential
from pandrator.web.credentials.manager_proxy import ManagerProxyError
from pandrator.web.db.models import AppSetting
from pandrator_mcp.host_config import HOST_PROGRAMS, render_bridge
from pandrator_mcp.request_context import begin_assistant, correlation_headers, end_assistant
from tests.test_account_authentication_integration import case as case  # noqa: F401
from tests.test_collaboration_authentication import PASSWORD, enable, new_account

URL = "/api/v1/automation/assistants"
POSIX_WORKSPACE = "/home/ada/Mis Libros d'été & more"
WINDOWS_WORKSPACE = "C:\\Users\\Zoë O'Brien\\My Books & more"
TERMINAL_HOSTS = {"claude-code", "codex", "opencode"}


def windows_arguments(line: str) -> list[str]:
    """Split a command line as CommandLineToArgvW does, for arguments after the first."""

    arguments: list[str] = []
    current: list[str] = []
    quoted = started = False
    index = 0
    while index < len(line):
        character = line[index]
        if character == "\\":
            end = index
            while end < len(line) and line[end] == "\\":
                end += 1
            count = end - index
            if end < len(line) and line[end] == '"':
                current.append("\\" * (count // 2))
                if count % 2:
                    current.append('"')
                    end += 1
            else:
                current.append("\\" * count)
            started = True
            index = end
            continue
        if character == '"':
            quoted = not quoted
            started = True
        elif character in " \t" and not quoted:
            if started:
                arguments.append("".join(current))
                current, started = [], False
        else:
            current.append(character)
            started = True
        index += 1
    if started:
        arguments.append("".join(current))
    return arguments


def bridge(host: str, system: str, workspace: str):
    separator = "\\" if system == "windows" else "/"
    command = separator.join((workspace, "Pandrator", "bin", "launcher"))
    arguments = ["--workspace", workspace, "mcp-stdio"]
    return render_bridge(host, command, arguments, "pandrator", system), command, arguments


@pytest.mark.parametrize("system", ["linux", "macos", "windows"])
@pytest.mark.parametrize("host", [program.id for program in HOST_PROGRAMS])
def test_every_program_gets_the_bridge_without_a_key(host: str, system: str) -> None:
    workspace = WINDOWS_WORKSPACE if system == "windows" else POSIX_WORKSPACE
    result, command, arguments = bridge(host, system, workspace)
    assert result.kind == ("command" if host in TERMINAL_HOSTS else "file")
    assert "Bearer" not in result.text and "Authorization" not in result.text
    if result.kind == "command":
        assert result.file is None and "\n" not in result.text
        split = windows_arguments(result.text) if system == "windows" else shlex.split(result.text)
        assert split[split.index("--") + 1 :] == [command, *arguments]
        assert split[0] in {"claude", "codex", "opencode"}
        # A bare -- would be PowerShell's own.
        assert system != "windows" or ' "--" ' in result.text
        if host == "opencode":
            assert "PANDRATOR_MCP_TOOLSETS=work" in split
        return
    assert result.file is not None
    assert result.file.startswith("%" if system == "windows" else "~/")
    assert ("/" not in result.file) == (system == "windows")
    entry = json.loads(result.text)
    server = next(iter(entry.values()))["pandrator"]
    assert (server["command"], server["args"]) == (command, arguments)


def test_windows_paths_a_shell_would_change_get_a_file_entry_instead() -> None:
    for workspace in ("C:\\$books", "C:\\a`b", "C:\\%TEMP%", "C:\\\u201cbooks\u201d"):
        result, _command, arguments = bridge("claude-code", "windows", workspace)
        assert result.kind == "file", workspace
        assert json.loads(result.text)["mcpServers"]["pandrator"]["args"] == arguments
    opencode, _command, _arguments = bridge("opencode", "windows", "C:\\$books")
    server = json.loads(opencode.text)["mcp"]["servers"]["pandrator"]
    assert "OpenCode 2" in opencode.after
    assert server["environment"] == {"PANDRATOR_MCP_TOOLSETS": "work"}


def test_a_windows_argument_ending_in_a_backslash_keeps_its_quote() -> None:
    result = render_bridge(
        "codex", "D:\\m.exe", ["--workspace", "D:\\my books\\"], "pandrator", "windows"
    )
    assert windows_arguments(result.text)[-1] == "D:\\my books\\"


def test_the_program_is_named_in_the_headers_cleaned() -> None:
    assert "X-Pandrator-Assistant" not in correlation_headers()
    token = begin_assistant("claude/code\r\n\u00e9" + "x" * 90, "1.0")
    try:
        value = correlation_headers()["X-Pandrator-Assistant"]
    finally:
        end_assistant(token)
    assert value == ("claude-code" + "x" * 90)[:80]
    assert parse_assistant("codex-mcp-client/0.1\n\u00e9") == ("codex-mcp-client", "0.1")
    assert parse_assistant(" /1") is None
    assert len("".join(parse_assistant("a" * 200) or ())) == 80


def assistant(case, user_id: str | None = None):
    """A client with an assistant's credential for an account."""
    user_id = user_id or case.auth.initial_account().user_id
    with case.database.snapshot_session() as session:
        revision = session.scalar(
            select(UserCredential.auth_revision).where(UserCredential.user_id == user_id)
        )
    _token, raw = case.auth.create_api_token(
        "Assistant", scopes=USER_BROWSER_SCOPES, user_id=user_id, auth_revision=revision
    )
    client = case.app.test_client()

    def call(name: str):
        response = client.get(
            "/api/v1/sessions", headers={"Authorization": f"Bearer {raw}", HEADER: name}
        )
        assert response.status_code == 200, response.get_json()

    return call


def calls(case) -> list[dict[str, str]]:
    response = case.client.get(URL)
    assert response.status_code == 200, response.get_json()
    return response.get_json()["calls"]


def test_the_last_call_of_each_name_is_kept_at_most_every_ten_minutes(case) -> None:
    call = assistant(case)
    start = datetime(2026, 12, 31, 12, tzinfo=UTC)
    writer = case.database.immediate_session
    for minutes, expected in ((0, 0), (5, 0), (11, 11)):
        with (
            patch.object(
                assistant_calls, "utcnow", return_value=start + timedelta(minutes=minutes)
            ),
            patch.object(case.database, "immediate_session", wraps=writer) as written,
        ):
            call("claude-code/2.0")
        # The token's own "last used" takes the writer too; this one does not wait long.
        ours = [item for item in written.call_args_list if item.kwargs["busy_timeout_ms"] == 50]
        assert len(ours) == (1 if minutes in (0, 11) else 0), minutes
        [stored] = calls(case)
        assert stored["name"] == "claude-code" and stored["version"] == "2.0"
        assert datetime.fromisoformat(stored["at"]) == start + timedelta(minutes=expected)

    for number in range(21):
        with patch.object(
            assistant_calls, "utcnow", return_value=start + timedelta(hours=1, seconds=number)
        ):
            call(f"program-{number}/1")
    names = [item["name"] for item in calls(case)]
    assert len(names) == 20
    assert names[0] == "program-20" and names[-1] == "program-1"


def test_only_an_assistant_s_credential_is_written_down(case) -> None:
    response = case.client.get("/api/v1/sessions", headers={HEADER: "a-browser/1"})
    assert response.status_code == 200
    assert case.app.test_client().get("/api/v1/sessions", headers={HEADER: "nobody/1"}).status_code
    assert calls(case) == []


def test_a_failure_to_write_it_down_does_not_fail_the_request(case) -> None:
    call = assistant(case)
    with patch.object(assistant_calls.AssistantCalls, "_write", side_effect=OSError("full disk")):
        call("claude-code/2")
    assert calls(case) == []


def test_nobody_can_overwrite_the_calls_through_the_settings_route(case) -> None:
    assistant(case)("claude-code/2")
    with case.database.snapshot_session() as session:
        [key] = session.scalars(
            select(AppSetting.key).where(AppSetting.key.startswith("assistants."))
        )
    response = case.client.put(
        f"/api/v1/settings/{key}",
        json={"value": {"calls": []}},
        headers={"X-CSRF-Token": case.csrf, "If-Match": '"0"'},
    )
    assert response.status_code in {200, 403, 422}
    assert [item["name"] for item in calls(case)] == ["claude-code"]


def manager(case, monkeypatch, answer=None, error=None) -> list[str]:
    asked: list[str] = []
    proxy = case.app.extensions["pandrator"]["manager_bridge"]

    def request_json(method, path, **_options):
        asked.append(path)
        if error is not None:
            raise error
        return answer, 200

    monkeypatch.setattr(proxy, "descriptor_path", Path("manager.json"))
    monkeypatch.setattr(proxy, "request_json", request_json)
    return asked


ANSWER = {
    "server_name": "pandrator",
    "command": "/opt/pandrator/bin/launcher",
    "args": ["--workspace", "/opt", "mcp-stdio"],
    "ready": True,
    "reason": None,
}


def test_the_administrator_at_the_computer_gets_a_line_for_each_program(case, monkeypatch) -> None:
    asked = manager(case, monkeypatch, ANSWER)
    payload = case.client.get(URL).get_json()
    assert asked == ["/v1/automation/assistant-command"]
    assert (payload["here"], payload["ready"], payload["remote"]) == (True, True, None)
    assert [item["id"] for item in payload["programs"]] == [item.id for item in HOST_PROGRAMS]
    assert payload["folders"] is False


def test_an_older_manager_is_asked_to_be_updated(case, monkeypatch) -> None:
    manager(case, monkeypatch, error=ManagerProxyError("not_found", "Not found", status=404))
    payload = case.client.get(URL).get_json()
    assert (payload["here"], payload["ready"], payload["programs"]) == (True, False, [])
    assert payload["reason"].startswith("Update the Manager")


@pytest.mark.parametrize(
    "request_from",
    [
        {"environ_overrides": {"REMOTE_ADDR": "192.168.1.20"}},
        {"headers": {"X-Forwarded-For": "203.0.113.7"}},
    ],
    ids=["another-computer", "undeclared-proxy"],
)
def test_another_computer_gets_no_command(case, monkeypatch, request_from) -> None:
    asked = manager(case, monkeypatch, ANSWER)
    payload = case.client.get(URL, **request_from).get_json()
    assert asked == [] and payload["here"] is False and payload["programs"] == []
    assert payload["remote"]["origin"] == "http://localhost"
    assert payload["remote"]["steps"][2] == "pandrator-mcp target login pandrator"


def test_an_ordinary_user_at_the_computer_gets_no_command(case, monkeypatch) -> None:
    asked = manager(case, monkeypatch, ANSWER)
    enable(case, monkeypatch)
    account = new_account(case)
    client = case.app.test_client()
    signed_in = client.post(
        "/api/v1/auth/login", json={"login_name": "alice", "password": PASSWORD}
    )
    assert signed_in.status_code == 200
    assistant(case, account.user_id)("codex-mcp-client/1")
    response = client.get(URL)
    assert response.status_code == 200, response.get_json()
    payload = response.get_json()
    assert asked == [] and payload["here"] is False and payload["folders"] is False
    assert [item["name"] for item in payload["calls"]] == ["codex-mcp-client"]


def test_an_assistant_s_credential_cannot_read_the_page(case) -> None:
    _token, raw = case.auth.create_api_token("Assistant", scopes=ALL_SCOPES)
    response = case.app.test_client().get(URL, headers={"Authorization": f"Bearer {raw}"})
    assert response.status_code == 403


@unittest.skipIf(sys.version_info < (3, 11), "the MCP server needs Python 3.11")
def test_the_bridge_over_stdio_lists_the_tools_and_names_its_client(case, tmp_path) -> None:
    pytest.importorskip("mcp")
    import anyio
    from mcp import Client, StdioServerParameters
    from mcp.types import Implementation
    from werkzeug.serving import make_server

    _token, raw = case.auth.create_api_token("Assistant", scopes=ALL_SCOPES)
    server = make_server("127.0.0.1", 0, case.app, threaded=True)
    assert server.socket.family == socket.AF_INET
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    configuration = tmp_path / "targets.json"
    configuration.write_text(
        json.dumps(
            {
                "schema_version": "1",
                "targets": [
                    {
                        "name": "own",
                        "mode": "private_network",
                        "application_origin": f"http://127.0.0.1:{server.server_port}",
                        "allowed_private_cidrs": ["127.0.0.1/32"],
                        "allow_insecure_private_network": True,
                        "application_credential": {
                            "backend": "environment",
                            "reference": "PANDRATOR_TEST_ASSISTANT",
                            "audience": "application",
                        },
                    }
                ],
            }
        ),
        "utf-8",
    )

    async def talk() -> None:
        parameters = StdioServerParameters(
            command=sys.executable,
            args=[
                "-m",
                "pandrator_mcp",
                "stdio",
                "--target",
                "own",
                "--config",
                str(configuration),
            ],
            cwd=str(Path(__file__).resolve().parents[1]),
            env={"PANDRATOR_TEST_ASSISTANT": raw, "PANDRATOR_MCP_TOOLSETS": "work"},
        )
        info = Implementation(name="Claude Code", version="9.9")
        async with Client(parameters, client_info=info, raise_exceptions=True) as client:
            names = {tool.name for tool in (await client.list_tools()).tools}
            assert "pandrator_list_sessions" in names
            result = await client.call_tool("pandrator_list_sessions", {})
            assert not result.is_error, result.content

    try:
        anyio.run(talk)
    finally:
        server.shutdown()
        thread.join(timeout=10)
        server.server_close()
    [call] = calls(case)
    assert (call["name"], call["version"]) == ("Claude Code", "9.9")
