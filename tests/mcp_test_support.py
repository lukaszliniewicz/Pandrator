"""One MCP server for the many tests in which only the application changes."""

from __future__ import annotations

from dataclasses import fields
from typing import Any

from pandrator_mcp.server import build_server

_servers: dict[str, tuple[Any, Any]] = {}


def shared_server(runtime: Any, kind: str) -> Any:
    """A server that works with ``runtime``, built once for each ``kind``.

    Building one describes more than a hundred tools and takes a second. A
    kind stands for runtimes made by the same fixture: the server keeps the
    first of them, which takes over everything the present one holds.
    """
    if kind not in _servers:
        _servers[kind] = (runtime, build_server(runtime))
    kept, server = _servers[kind]
    if kept is not runtime:
        for field in fields(runtime):
            setattr(kept, field.name, getattr(runtime, field.name))
    return server
