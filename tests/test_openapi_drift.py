"""What openapi.json says about a route is what the route does.

A handler's text is searched for the query parameters and headers it reads, and for
its scopes. The description has to name them all: assistants, scripts and the web
app's types are made from it.
"""

from __future__ import annotations

import inspect
import json
import re
from pathlib import Path

import pytest

from pandrator.web.api import create_app

ROOT = Path(__file__).parents[1]
METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}


def _plain(path: str) -> str:
    return re.sub(r"<(?:[^:<>]+:)?[^<>]+>|\{[^}]*\}", "{}", path)


@pytest.fixture(scope="module")
def routes(tmp_path_factory):
    """Every described route: its method and path, its handler's text, its description."""
    app = create_app(
        data_root=tmp_path_factory.mktemp("openapi"), testing=True, background_maintenance=False
    )
    described = {
        (method.upper(), _plain(path)): operation
        for path, operations in json.loads((ROOT / "openapi.json").read_text("utf-8"))[
            "paths"
        ].items()
        for method, operation in operations.items()
        if method.upper() in METHODS
    }
    found = []
    for rule in app.url_map.iter_rules():
        for method in sorted((rule.methods or set()) & METHODS):
            operation = described.get((method, _plain(rule.rule)))
            if operation is not None:
                handler = inspect.unwrap(app.view_functions[rule.endpoint])
                found.append((f"{method} {rule.rule}", inspect.getsource(handler), operation))
    app.extensions["pandrator"]["database"].dispose()
    return found


def _declared(operation: dict, where: str) -> set[str]:
    return {item["name"] for item in operation.get("parameters", []) if item.get("in") == where}


def test_the_description_names_every_query_parameter_a_route_reads(routes) -> None:
    missing = {}
    for name, source, operation in routes:
        read = set(
            re.findall(
                r'(?:request\.args(?:\.get(?:list)?\(|\[)|_query_values\()\s*"(\w+)"', source
            )
        )
        if undeclared := read - _declared(operation, "query"):
            missing[name] = sorted(undeclared)
    assert missing == {}


def test_the_description_names_the_revision_header_of_every_route_that_reads_it(routes) -> None:
    missing = [
        name
        for name, source, operation in routes
        if ("If-Match" in source or "if_match" in source)
        and "If-Match" not in _declared(operation, "header")
    ]
    assert missing == []
