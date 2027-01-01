"""What the page "AI assistants" shows: how to connect one, and which have called."""

from __future__ import annotations

import ipaddress
import os
import socket
from pathlib import Path
from urllib.parse import urlsplit

from flask import current_app, jsonify, request

from ..accounts.assistant_calls import HEADER, AssistantCalls
from ..accounts.auth import Principal
from ..credentials.manager_credential import is_loopback_address
from ..credentials.manager_proxy import ManagerProxyError
from ..http.domain_blueprints import DomainBlueprints
from ..http.route_context import RouteContext

#: Credentials that programs use; a person's own browser session is not one.
_ASSISTANT_KINDS = frozenset({"automation_client", "manager_bootstrap", "api_token"})
#: To read, make and change projects, run them and stop them again.
_REMOTE_SCOPES = ("app.read", "app.write", "app.run", "app.cancel")


def _managed_targets() -> Path | None:
    """The target file of the managed MCP service, if there is one."""

    workspace = str(os.environ.get("PANDRATOR_WORKSPACE") or "").strip()
    if not workspace:
        return None
    return Path(workspace).expanduser().resolve(strict=False) / "Pandrator/state/mcp-targets.json"


def _has_managed_target() -> bool:
    configuration = _managed_targets()
    if configuration is None:
        return False
    try:
        from pandrator_mcp.targets import TargetStore

        profiles = TargetStore(configuration).load(missing_ok=True)
    except Exception:
        return False
    return any(profile.name == "managed-local" for profile in profiles)


def _browser_is_here() -> bool:
    # A proxy that was not declared with --proxy-hops makes every caller look local.
    if not current_app.config.get("PANDRATOR_PROXY_HOPS") and (
        request.headers.get("X-Forwarded-For") or request.headers.get("Forwarded")
    ):
        return False
    return is_loopback_address(request.remote_addr)


def _programs(manager) -> tuple[bool, str | None, list[dict[str, str | None]]]:
    """Whether the bridge is ready, why not, and the line or entry for each program."""

    try:
        from pandrator_mcp.host_config import HOST_PROGRAMS, render_bridge, this_system
    except ImportError:
        return False, "This Pandrator installation does not include assistant support.", []
    try:
        answer, _status = manager.request_json(
            "GET", "/v1/automation/assistant-command", timeout=10
        )
    except ManagerProxyError as error:
        if error.status == 404:
            return False, "Update the Manager to connect an assistant from this page.", []
        return False, str(error), []
    programs = []
    for program in HOST_PROGRAMS:
        bridge = render_bridge(
            program.id,
            str(answer["command"]),
            [str(item) for item in answer["args"]],
            str(answer["server_name"]),
            this_system(),
        )
        programs.append(
            {
                "id": program.id,
                "name": program.name,
                "kind": bridge.kind,
                "text": bridge.text,
                "file": bridge.file,
                "after": bridge.after,
            }
        )
    return bool(answer.get("ready")), answer.get("reason"), programs


def _remote_steps(origin: str, *, managed: bool, here: bool) -> list[str]:
    """The lines for a computer that reaches this server over ``origin``."""

    parsed = urlsplit(origin)
    try:
        records = socket.getaddrinfo(parsed.hostname, parsed.port or 443, type=socket.SOCK_STREAM)
        addresses = [ipaddress.ip_address(str(item[4][0]).split("%")[0]) for item in records]
    except (OSError, ValueError):
        addresses = []
    if not here:
        # A server may know its own name by a loopback address that nobody else can use.
        addresses = [item for item in addresses if not item.is_loopback]
    if parsed.scheme == "https" and addresses and all(item.is_global for item in addresses):
        mode = ["--mode", "external" if managed else "external-application"]
        network: list[str] = []
    else:
        mode = ["--mode", "lan"]
        allowed = dict.fromkeys(f"{item}/{item.max_prefixlen}" for item in addresses)
        network = [
            part
            for cidr in (allowed or ["SERVER-IP-ADDRESS/32"])
            for part in ("--allowed-cidr", cidr)
        ]
        if parsed.scheme == "http":
            network.append("--allow-insecure-http")
    add = [
        "pandrator-mcp target add pandrator",
        *mode,
        "--origin",
        f'"{origin}"' if "[" in origin else origin,
        *network,
        *(part for scope in _REMOTE_SCOPES for part in ("--scope", scope)),
    ]
    return [
        'pipx install "pandrator-mcp[credential-stores]"',
        " ".join(add),
        "pandrator-mcp target login pandrator",
        "pandrator-mcp host-config claude-code --target pandrator --server-name pandrator",
    ]


def register_assistant_routes(app: DomainBlueprints, context: RouteContext) -> None:
    services = context.services
    error_response = context.guards.error_response
    require_scope = context.guards.require_scope
    calls = AssistantCalls(services.database)

    def note_assistant(response):
        header = request.headers.get(HEADER)
        if header:
            principal = context.guards.principal()
            if principal is not None and principal.kind in _ASSISTANT_KINDS and principal.user_id:
                calls.record(principal.user_id, header)
        return response

    context.guards.app.after_request(note_assistant)

    def administrator(principal: Principal) -> bool:
        try:
            services.auth.require_administrator(principal)
        except PermissionError:
            return False
        return True

    @app.get("/api/v1/automation/assistants")
    @require_scope("app.read")
    def automation_assistants():
        principal = context.guards.principal()
        if principal is None or principal.kind != "owner_session" or not principal.user_id:
            return error_response(
                "scope_denied", "Sign in in the browser to connect an assistant.", 403
            )
        is_administrator = administrator(principal)
        browser_here = _browser_is_here()
        here = browser_here and is_administrator and services.manager_bridge.configured
        ready, reason, programs, remote = True, None, [], None
        if here:
            ready, reason, programs = _programs(services.manager_bridge)
        else:
            identity = services.identity.snapshot(observed_origin=request.url_root)
            remote = {
                "origin": identity.canonical_origin,
                "steps": _remote_steps(
                    identity.canonical_origin, managed=identity.managed, here=browser_here
                ),
            }
        response = jsonify(
            here=here,
            ready=ready,
            reason=reason,
            programs=programs,
            remote=remote,
            calls=calls.read(principal.user_id),
            folders=is_administrator and _has_managed_target(),
        )
        response.headers["Cache-Control"] = "private, no-store"
        return response
