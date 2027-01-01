"""Every route says who may use it, and the API description says the same."""

from __future__ import annotations

import re

import pytest

from pandrator.web.api import create_app
from pandrator.web.http_lifecycle import ROUTE_SCOPES, ApiGuards
from pandrator.web.openapi import build_openapi_document

METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}
# Whoever signs in, or asks whether Pandrator is there, has no scopes yet.
OPEN = {
    "GET /api/v1/auth/automation/authorize",
    "POST /api/v1/auth/automation/authorize",
    "POST /api/v1/auth/automation/token",
    "POST /api/v1/auth/bootstrap",
    "POST /api/v1/auth/login",
    "POST /api/v1/auth/manager-bootstrap",
    "POST /api/v1/auth/manager-browser-bootstrap",
    "POST /api/v1/auth/password-reset",
    "POST /api/v1/auth/password-reset/check",
    "GET /api/v1/auth/status",
    "GET /api/v1/health",
    "GET /api/v1/openapi.json",
    "POST /api/v1/public-links/{}/redeem",
    # Only the Manager of this computer, with its own credential.
    "GET /api/v1/running-work",
    "POST /api/v1/running-work/continue",
    "POST /api/v1/running-work/pause",
}


def route_scopes(view, method: str) -> frozenset[str]:
    stated = getattr(view, ROUTE_SCOPES, ())
    return frozenset([stated[method]] if isinstance(stated, dict) else stated)


@pytest.fixture(scope="module")
def asked(tmp_path_factory):
    app = create_app(
        data_root=tmp_path_factory.mktemp("scopes"), testing=True, background_maintenance=False
    )
    found = {
        f"{method} {re.sub(r'<[^>]+>', '{}', rule.rule)}": route_scopes(
            app.view_functions[rule.endpoint], method
        )
        for rule in app.url_map.iter_rules()
        if rule.rule.startswith("/api/v1")
        for method in (rule.methods or set()) & METHODS
    }
    app.extensions["pandrator"]["database"].engine.dispose()
    return found


def test_every_route_states_its_scopes(asked):
    assert {route for route, scopes in asked.items() if not scopes} == OPEN


def test_the_description_names_what_each_route_asks_for(asked):
    missing, browser_only = {}, {}
    for path, operations in build_openapi_document()["paths"].items():
        for method, operation in operations.items():
            route = f"{method.upper()} {re.sub(r'{[^}]*}', '{}', path)}"
            scopes = asked.get(route)
            security = operation.get("security") or [] if isinstance(operation, dict) else []
            # A guest's own sign-in carries the scopes of its link.
            if not scopes or any("projectLinkSession" in entry for entry in security):
                continue
            # Only the browser where a person signed in: no assistant's sign-in to name.
            if security == [{"cookieAuth": []}]:
                browser_only[route] = operation["x-required-scopes"]
                continue
            stated = {scope for entry in security for scope in entry.get("nativeOAuth", ())}
            if not scopes <= stated:
                missing[route] = sorted(scopes - stated)
    assert not missing, "Name these in the entries, or in pandrator/web/openapi_scopes.py"
    assert browser_only == {"POST /api/v1/auth/password": ["app.write"]}


def test_a_route_names_its_scopes_once():
    guards = ApiGuards.__new__(ApiGuards)
    for arguments in (((), {}), (("app.read",), {"GET": "app.read"})):
        with pytest.raises(TypeError, match="once"):
            guards.require_scope(*arguments[0], **arguments[1])
