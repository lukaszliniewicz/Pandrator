"""Configuration renderers for supported MCP hosts."""

from __future__ import annotations

import json
import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from .toolsets import parse_toolsets

HostKind = Literal[
    "codex",
    "claude-code",
    "opencode",
    "antigravity",
    "claude-desktop",
    "cursor",
    "vscode",
]
HostTransport = Literal["stdio", "http"]
BridgeSystem = Literal["linux", "macos", "windows"]


@dataclass(frozen=True, slots=True)
class HostProgram:
    id: HostKind
    name: str
    file: str
    format: Literal["toml", "json"]
    transports: tuple[HostTransport, ...]
    #: It reads every tool before the first word, so it gets those for the work itself.
    reads_every_tool: bool = False


HOST_PROGRAMS: tuple[HostProgram, ...] = (
    HostProgram(
        id="codex",
        name="Codex",
        file=".codex/config.toml",
        format="toml",
        transports=("stdio", "http"),
    ),
    HostProgram(
        id="claude-code",
        name="Claude Code",
        file=".mcp.json",
        format="json",
        transports=("stdio", "http"),
    ),
    HostProgram(
        id="opencode",
        name="OpenCode",
        file="opencode.json",
        format="json",
        transports=("stdio", "http"),
        reads_every_tool=True,
    ),
    HostProgram(
        id="antigravity",
        name="Antigravity",
        file=".agents/mcp_config.json",
        format="json",
        transports=("stdio", "http"),
    ),
    HostProgram(
        id="claude-desktop",
        name="Claude Desktop",
        file="claude_desktop_config.json",
        format="json",
        transports=("stdio",),
    ),
    HostProgram(
        id="cursor",
        name="Cursor (now Grok Build)",
        file=".cursor/mcp.json",
        format="json",
        transports=("stdio", "http"),
    ),
    HostProgram(
        id="vscode",
        name="VS Code",
        file=".vscode/mcp.json",
        format="json",
        transports=("stdio", "http"),
    ),
)

HOST_IDS: tuple[HostKind, ...] = tuple(program.id for program in HOST_PROGRAMS)
HTTP_HOST_IDS: tuple[HostKind, ...] = tuple(
    program.id for program in HOST_PROGRAMS if "http" in program.transports
)
_HOSTS_BY_ID = {program.id: program for program in HOST_PROGRAMS}

_SERVER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")


@dataclass(frozen=True, slots=True)
class HostConfig:
    host: HostKind
    server_name: str
    content_type: str
    suggested_filename: str
    content: str

    def as_dict(self) -> dict[str, str]:
        return {
            "schema_version": "1",
            "host": self.host,
            "server_name": self.server_name,
            "content_type": self.content_type,
            "suggested_filename": self.suggested_filename,
            "content": self.content,
        }


def _program(host: str) -> HostProgram:
    program = _HOSTS_BY_ID.get(host)
    if program is None:
        raise ValueError(f"Unsupported MCP host: {host}")
    return program


def _validated_name(value: str) -> str:
    name = str(value or "").strip()
    if not _SERVER_NAME.fullmatch(name):
        raise ValueError(
            "Host server names must contain 1-120 letters, numbers, dots, underscores, or hyphens."
        )
    return name


def _stdio_command(
    *,
    target: str,
    configuration_path: Path,
    executable: str,
    toolsets: str,
) -> tuple[str, list[str]]:
    selected_executable = str(executable or "").strip()
    if not selected_executable:
        raise ValueError("The Pandrator MCP executable is required.")
    selected_target = _validated_name(target)
    path = configuration_path.expanduser().resolve(strict=False)
    return (
        selected_executable,
        [
            "stdio",
            "--target",
            selected_target,
            "--config",
            str(path),
            *(("--toolsets", toolsets) if toolsets else ()),
        ],
    )


def _toolsets(program: HostProgram, chosen: str | None) -> str:
    """The sets to write down: those that were asked for, or what suits the program.

    Empty where nothing needs to be said. "all" that was asked for is written down, since
    the program may hand on a PANDRATOR_MCP_TOOLSETS of its own.
    """

    if chosen is None:
        return "work" if program.reads_every_tool else ""
    parse_toolsets(chosen)
    return chosen


def _content_type(program: HostProgram) -> str:
    return "application/toml" if program.format == "toml" else "application/json"


def render_host_config(
    host: HostKind,
    *,
    target: str,
    configuration_path: Path,
    executable: str = "pandrator-mcp",
    server_name: str | None = None,
    toolsets: str | None = None,
) -> HostConfig:
    """Render one pasteable host fragment without target credentials."""

    program = _program(host)
    if "stdio" not in program.transports:
        raise ValueError(f"{program.name} does not support a program started over standard input.")
    selected_name = _validated_name(server_name or f"pandrator-{target}")
    command, arguments = _stdio_command(
        target=target,
        configuration_path=configuration_path,
        executable=executable,
        toolsets=_toolsets(program, toolsets),
    )

    return HostConfig(
        host=host,
        server_name=selected_name,
        content_type=_content_type(program),
        suggested_filename=program.file,
        content=_stdio_entry(program, selected_name, command, arguments),
    )


def _stdio_entry(
    program: HostProgram,
    name: str,
    command: str,
    arguments: list[str],
    environment: dict[str, str] | None = None,
    *,
    nested: bool = False,
) -> str:
    """The entry that starts a program over standard input, in the host's own format.

    ``nested``: that of OpenCode 2, which reads the servers one level deeper than OpenCode 1.
    """

    if program.id == "codex":
        quoted_name = json.dumps(name, ensure_ascii=False)
        quoted_arguments = ", ".join(json.dumps(item, ensure_ascii=False) for item in arguments)
        return (
            f"[mcp_servers.{quoted_name}]\n"
            f"command = {json.dumps(command, ensure_ascii=False)}\n"
            f"args = [{quoted_arguments}]\n"
            "enabled = true\n"
            'default_tools_approval_mode = "writes"\n'
            "startup_timeout_sec = 20\n"
            "tool_timeout_sec = 120\n"
        )

    server: dict[str, object]
    if program.id == "opencode":
        server = {"type": "local", "command": [command, *arguments]}
        if environment:
            server["environment"] = environment
        payload: dict[str, object] = {
            "$schema": "https://opencode.ai/config.json",
            "mcp": {"servers": {name: server}} if nested else {name: server},
        }
    else:
        server = {"command": command, "args": arguments}
        if program.id in {"claude-code", "cursor", "vscode"}:
            server = {"type": "stdio", **server}
        if environment:
            server["env"] = environment
        payload = {"servers" if program.id == "vscode" else "mcpServers": {name: server}}
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


@dataclass(frozen=True, slots=True)
class BridgeConfig:
    """How one program is connected to the bridge of this computer; no key in it."""

    host: HostKind
    name: str
    #: ``command``: one line for a terminal. ``file``: an entry for the person's own file.
    kind: Literal["command", "file"]
    text: str
    file: str | None
    after: str


#: Where each program keeps the person's own configuration, below the home folder.
_PERSONAL_FILES: dict[HostKind, str] = {
    "codex": ".codex/config.toml",
    "claude-code": ".claude.json",
    "opencode": ".config/opencode/opencode.json",
    "antigravity": ".gemini/config/mcp_config.json",
    "cursor": ".cursor/mcp.json",
}
_APPLICATION_FILES: dict[HostKind, str] = {
    "claude-desktop": "Claude/claude_desktop_config.json",
    "vscode": "Code/User/mcp.json",
}


def this_system() -> BridgeSystem:
    if sys.platform == "win32":
        return "windows"
    return "macos" if sys.platform == "darwin" else "linux"


def personal_file(host: HostKind, system: BridgeSystem) -> str:
    """The file of the person's own configuration, as they would write it."""

    if host in _APPLICATION_FILES:
        base = {
            "linux": "~/.config",
            "macos": "~/Library/Application Support",
            "windows": "%APPDATA%",
        }[system]
        path = f"{base}/{_APPLICATION_FILES[host]}"
    else:
        home = "%USERPROFILE%" if system == "windows" else "~"
        path = f"{home}/{_PERSONAL_FILES[host]}"
    return path.replace("/", "\\") if system == "windows" else path


def _terminal_arguments(
    host: HostKind, name: str, command: str, arguments: list[str]
) -> list[str] | None:
    """The program's own command that adds a server, if it is one for a terminal."""

    bridge = ["--", command, *arguments]
    if host == "claude-code":
        return ["claude", "mcp", "add", "--scope", "user", name, *bridge]
    if host == "codex":
        return ["codex", "mcp", "add", name, *bridge]
    if host == "opencode":
        environment = f"PANDRATOR_MCP_TOOLSETS={_work_toolsets()}"
        return ["opencode", "mcp", "add", name, "--global", "--env", environment, *bridge]
    return None


def _work_toolsets() -> str:
    return _toolsets(_program("opencode"), None)


#: What cmd and PowerShell both take as written.
_WINDOWS_PLAIN = re.compile(r"[A-Za-z0-9_\\/:.-]+")
#: Inside double quotes PowerShell still reads these, and takes curly quotes for quotes.
_WINDOWS_UNSAFE = re.compile('["$`\u201c\u201d\u201e\\x00-\\x1f]')


def _windows_line(arguments: list[str]) -> str | None:
    """One line that cmd and PowerShell read alike, or None if there is none."""

    # cmd replaces %NAME% even inside quotes, also across two arguments.
    if sum(item.count("%") for item in arguments) > 1:
        return None
    quoted = []
    for item in arguments:
        if _WINDOWS_UNSAFE.search(item):
            return None
        # A bare -- is PowerShell's own, and a program installed by npm would lose it.
        if item != "--" and _WINDOWS_PLAIN.fullmatch(item):
            quoted.append(item)
            continue
        # Backslashes before the closing quote would otherwise take it along.
        trailing = len(item) - len(item.rstrip("\\"))
        quoted.append('"' + item + "\\" * trailing + '"')
    return " ".join(quoted)


def render_bridge(
    host: HostKind,
    command: str,
    args: list[str],
    server_name: str,
    system: BridgeSystem,
) -> BridgeConfig:
    """Connect a program to a command that finds the installation itself."""

    program = _program(host)
    name = _validated_name(server_name)
    arguments = [str(item) for item in args]
    terminal = _terminal_arguments(host, name, command, arguments)
    if terminal is not None:
        line = _windows_line(terminal) if system == "windows" else shlex.join(terminal)
        if line is not None:
            after = f"Run the line in a terminal, then start {program.name} again."
            if host == "opencode":
                after += " The command needs OpenCode 2 or newer."
            return BridgeConfig(host, name, "command", line, None, after)
    environment = {"PANDRATOR_MCP_TOOLSETS": _work_toolsets()} if program.reads_every_tool else None
    restart = {
        "claude-desktop": "quit Claude Desktop completely and start it again",
        "vscode": 'use "Start" above the entry, or restart VS Code',
    }.get(host, f"restart {program.name}")
    after = (
        "Add the entry to the file beside what is already there; do not replace the file. "
        f"Then {restart}."
    )
    if host == "vscode":
        after += ' The command "MCP: Open User Configuration" opens the file.'
    elif host == "opencode":
        after += " The entry needs OpenCode 2 or newer."
    return BridgeConfig(
        host,
        name,
        "file",
        _stdio_entry(program, name, command, arguments, environment, nested=True),
        personal_file(host, system),
        after,
    )


def render_http_host_config(
    host: HostKind,
    *,
    endpoint: str,
    bearer_token: str,
    server_name: str = "pandrator",
    toolsets: str | None = None,
) -> HostConfig:
    """Render an explicitly secret-bearing local HTTP host configuration."""

    program = _program(host)
    if "http" not in program.transports:
        raise ValueError(
            f"{program.name} does not support a remote server address in its configuration file."
        )
    selected_name = _validated_name(server_name)
    selected_endpoint = str(endpoint or "").strip().rstrip("/")
    parsed = urlsplit(selected_endpoint)
    if (
        parsed.scheme != "http"
        or parsed.hostname not in {"127.0.0.1", "::1"}
        or parsed.path != "/mcp"
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Managed MCP host configuration requires the loopback HTTP /mcp endpoint.")
    chosen = _toolsets(program, toolsets) or "all"
    if chosen not in {"all", "work"}:
        raise ValueError("The managed service offers all tools, or those of 'work'.")
    if chosen == "work":
        selected_endpoint += "/work"
    token = str(bearer_token or "").strip()
    if len(token) < 43 or len(token) > 4096 or any(character.isspace() for character in token):
        raise ValueError("The managed MCP bearer credential is invalid.")
    authorization = f"Bearer {token}"

    if host == "codex":
        quoted_name = json.dumps(selected_name, ensure_ascii=False)
        content = (
            f"[mcp_servers.{quoted_name}]\n"
            f"url = {json.dumps(selected_endpoint, ensure_ascii=False)}\n"
            "enabled = true\n"
            'default_tools_approval_mode = "writes"\n'
            "startup_timeout_sec = 20\n"
            "tool_timeout_sec = 120\n\n"
            f"[mcp_servers.{quoted_name}.http_headers]\n"
            f"Authorization = {json.dumps(authorization, ensure_ascii=False)}\n"
        )
        return HostConfig(
            host=host,
            server_name=selected_name,
            content_type=_content_type(program),
            suggested_filename=program.file,
            content=content,
        )

    if host == "opencode":
        payload = {
            "$schema": "https://opencode.ai/config.json",
            "mcp": {
                selected_name: {
                    "type": "remote",
                    "url": selected_endpoint,
                    "enabled": True,
                    "oauth": False,
                    "headers": {"Authorization": authorization},
                }
            },
        }
    elif host == "claude-code":
        payload = {
            "mcpServers": {
                selected_name: {
                    "type": "http",
                    "url": selected_endpoint,
                    "headers": {"Authorization": authorization},
                }
            }
        }
    elif host == "vscode":
        payload = {
            "servers": {
                selected_name: {
                    "type": "http",
                    "url": selected_endpoint,
                    "headers": {"Authorization": authorization},
                }
            }
        }
    elif host == "cursor":
        payload = {
            "mcpServers": {
                selected_name: {
                    "url": selected_endpoint,
                    "headers": {"Authorization": authorization},
                }
            }
        }
    else:
        payload = {
            "mcpServers": {
                selected_name: {
                    "serverUrl": selected_endpoint,
                    "headers": {"Authorization": authorization},
                }
            }
        }

    return HostConfig(
        host=host,
        server_name=selected_name,
        content_type=_content_type(program),
        suggested_filename=program.file,
        content=json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
    )
