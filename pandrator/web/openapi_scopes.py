"""The scopes in the API description of routes whose entry does not name them itself.

``tests/test_route_scopes.py`` compares the description with what each route asks for.
"""

from __future__ import annotations

from typing import Any

_SCOPES: dict[str, tuple[tuple[str, str], ...]] = {
    "app.admin": (("get", "/api/v1/audit/events"),),
    "app.cancel": (
        ("post", "/api/v1/generation-runs/{runId}/cancel"),
        ("post", "/api/v1/jobs/{jobId}/cancel"),
    ),
    "app.credentials.read": (("get", "/api/v1/credentials"),),
    "app.read": (
        ("get", "/api/v1/artifacts/{artifactId}/pdf"),
        ("get", "/api/v1/credential-backends"),
        ("get", "/api/v1/events"),
        ("get", "/api/v1/events/snapshot"),
        ("get", "/api/v1/generation-operations/{operationId}"),
        ("get", "/api/v1/generation-runs/{runId}/coverage"),
        ("get", "/api/v1/jobs"),
        ("get", "/api/v1/jobs/{jobId}"),
        ("get", "/api/v1/jobs/{jobId}/logs"),
        ("get", "/api/v1/project-sizes"),
        ("get", "/api/v1/pronunciations"),
        ("get", "/api/v1/providers/profiles"),
        ("get", "/api/v1/sessions/{sessionId}/documents"),
        ("get", "/api/v1/sessions/{sessionId}/generation-segments"),
        ("get", "/api/v1/sessions/{sessionId}/outcome-plan"),
        ("get", "/api/v1/sessions/{sessionId}/output-assemblies/latest"),
        ("get", "/api/v1/sessions/{sessionId}/sources"),
        ("get", "/api/v1/sessions/{sessionId}/space"),
        ("get", "/api/v1/sessions/{sessionId}/stages/{stageKey}/artifacts"),
        ("get", "/api/v1/sessions/{sessionId}/stages/{stageKey}/impact"),
        ("get", "/api/v1/sessions/{sessionId}/stages/{stageKey}/settings-mismatches"),
        ("get", "/api/v1/sessions/{sessionId}/subtitles"),
        ("get", "/api/v1/sessions/{sessionId}/subtitles/catalog"),
        ("get", "/api/v1/sessions/{sessionId}/subtitles/review"),
    ),
    "app.run": (
        ("post", "/api/v1/dispatch-batches/{batchId}/split-boundaries"),
        ("delete", "/api/v1/generation-runs/{runId}"),
        ("post", "/api/v1/generation-runs/{runId}/pause"),
        ("post", "/api/v1/generation-runs/{runId}/resume"),
        ("post", "/api/v1/jobs/{jobId}/video-tail-decision"),
        ("post", "/api/v1/sessions/{sessionId}/generation-runs"),
        ("post", "/api/v1/sessions/{sessionId}/generation-runs/preview"),
        ("post", "/api/v1/sessions/{sessionId}/stages/{stageKey}/run"),
    ),
    "app.write": (
        ("post", "/api/v1/artifacts/{artifactId}/optimization-review"),
        ("post", "/api/v1/auth/logout"),
        ("post", "/api/v1/auth/password"),
        ("patch", "/api/v1/generation-segments/{segmentId}"),
        ("post", "/api/v1/generation-segments/{segmentId}/takes/{takeId}/select"),
        ("post", "/api/v1/pronunciations"),
        ("delete", "/api/v1/pronunciations/{entryId}"),
        ("patch", "/api/v1/pronunciations/{entryId}"),
        ("post", "/api/v1/sessions/{sessionId}/generation-plan"),
        ("patch", "/api/v1/sessions/{sessionId}/generation-segments"),
        ("put", "/api/v1/sessions/{sessionId}/outcome-plan"),
        ("post", "/api/v1/sessions/{sessionId}/output-assemblies"),
        ("post", "/api/v1/sessions/{sessionId}/reindex"),
        ("post", "/api/v1/sessions/{sessionId}/settings/resolve"),
        ("post", "/api/v1/sessions/{sessionId}/space/clear"),
        ("delete", "/api/v1/sessions/{sessionId}/sources/{attachmentId}"),
        ("post", "/api/v1/sessions/{sessionId}/subtitles/{stage}/review"),
        ("delete", "/api/v1/sources/{sourceAssetId}"),
        ("patch", "/api/v1/sources/{sourceAssetId}"),
        ("post", "/api/v1/sources/{sourceAssetId}/restore"),
        ("post", "/api/v1/uploads"),
    ),
    "manager.read": (
        ("get", "/api/v1/manager/logs"),
        ("get", "/api/v1/manager/operations"),
    ),
}


#: What only a person does, in the browser where they signed in.
_BROWSER_ONLY = (("post", "/api/v1/auth/password"),)


def _signed_in(operation: dict[str, Any]) -> dict[str, Any] | None:
    """The entry of ``security`` that names the scopes of an assistant's sign-in."""
    return next((item for item in operation.get("security") or () if "nativeOAuth" in item), None)


def state_scopes(paths: dict[str, Any]) -> None:
    """Name the scopes of these routes, and of every route in both of the usual places."""
    for scope, routes in _SCOPES.items():
        for method, path in routes:
            paths[path][method] |= {
                "x-required-scopes": [scope],
                "security": [{"cookieAuth": []}, {"bearerToken": []}, {"nativeOAuth": [scope]}],
            }
    for method, path in _BROWSER_ONLY:
        paths[path][method]["security"] = [{"cookieAuth": []}]
    browser_only = [paths[path][method] for method, path in _BROWSER_ONLY]
    for operations in paths.values():
        for operation in operations.values():
            if not isinstance(operation, dict) or operation in browser_only:
                continue
            named, entry = operation.get("x-required-scopes"), _signed_in(operation)
            security = operation.get("security", [{"cookieAuth": []}, {"bearerToken": []}])
            if entry is None and named and {"cookieAuth": []} in security:
                entry = {"nativeOAuth": []}
                operation["security"] = [*security, entry]
            if entry is None:
                continue
            scopes = [*entry["nativeOAuth"]]
            scopes += [scope for scope in named or () if scope not in scopes]
            entry["nativeOAuth"] = scopes
            operation["x-required-scopes"] = scopes
