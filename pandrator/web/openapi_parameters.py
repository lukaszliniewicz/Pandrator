"""Query parameters and revision headers of routes whose entry does not name them itself.

``tests/test_openapi_drift.py`` compares the description with what each route reads.
"""

from __future__ import annotations

from typing import Any

_WORKSPACE = "The workspace to work in; without it, the person's own."


def _query(name: str, description: str = "", *, required: bool = False, **schema: Any) -> dict:
    entry = {"name": name, "in": "query", "schema": {"type": "string"} | schema}
    if required:
        entry["required"] = True
    if description:
        entry["description"] = description
    return entry


def _limit(default: int) -> dict:
    return _query("limit", type="integer", minimum=1, default=default)


_PARAMETERS: dict[tuple[str, str], tuple[dict, ...]] = {
    ("get", "/api/v1/artifacts"): (
        _query("include_deleted", "Deleted files too.", type="boolean", default=False),
    ),
    ("get", "/api/v1/audit/events"): (
        _query("principal_subject", "Only what this person or program did."),
        _limit(100),
    ),
    ("get", "/api/v1/auth/automation/authorize"): (
        _query("response_type", required=True, enum=["code"]),
        _query("client_id", required=True),
        _query("client_name", "The name shown to the person who is asked."),
        _query("redirect_uri", required=True),
        _query("scope", "The scopes asked for, with spaces between them.", required=True),
        _query(
            "state",
            "Given back unchanged with the answer.",
            required=True,
            minLength=1,
            maxLength=200,
        ),
        _query("code_challenge", required=True),
        _query("code_challenge_method", required=True, enum=["S256"]),
        _query("expires_in_days", type="integer", minimum=1, maximum=90, default=30),
    ),
    ("get", "/api/v1/capabilities"): (
        _query("refresh", "Look again instead of using the last answer.", type="boolean"),
    ),
    ("get", "/api/v1/events"): (
        _query("after", "Only what is new after this cursor, the last id of an earlier answer."),
    ),
    ("get", "/api/v1/generation-operations/{operationId}"): (
        _query(
            "include_coverage", "With the passages still missing.", type="boolean", default=True
        ),
    ),
    ("get", "/api/v1/generation-runs/{runId}/coverage"): (
        _query("audio_version_side", enum=["before", "after"], default="after"),
    ),
    ("get", "/api/v1/jobs/{jobId}/logs"): (
        _limit(1000),
        _query("include_progress", "Progress lines too.", type="boolean", default=False),
    ),
    ("get", "/api/v1/manager/logs"): (
        _query("service_id", required=True),
        _query("bytes", "How much of the end of the log.", type="integer", default=65536),
    ),
    ("get", "/api/v1/manager/updates"): (
        _query("refresh", "Ask GitHub again instead of using the last answer.", enum=["1"]),
    ),
    ("get", "/api/v1/pronunciations"): (
        _query("workspace_id", _WORKSPACE),
        _query("session_id", "Also the entries of this project."),
        _query("q", "Words to look for."),
        _query("language"),
        _query("status"),
        _query("scope"),
        _query("cursor", "The next_cursor of the page before, to continue the list."),
        _limit(500),
    ),
    ("delete", "/api/v1/pronunciations/{entryId}"): (_query("workspace_id", _WORKSPACE),),
    ("get", "/api/v1/sessions"): (
        _query("q", "Words of the title to look for."),
        _query("query", "The earlier name of q.") | {"deprecated": True},
    ),
    ("get", "/api/v1/sessions/{sessionId}/agent-runs"): (_query("kind"),),
    ("get", "/api/v1/sessions/{sessionId}/dispatch-runs"): (_limit(50),),
    ("get", "/api/v1/sessions/{sessionId}/generation-segments"): (
        _query("status"),
        _query("verification", "Passages whose recording was checked with this result."),
    ),
    ("get", "/api/v1/sessions/{sessionId}/media-edit-dispatch-runs"): (_limit(50),),
    ("get", "/api/v1/sessions/{sessionId}/source-cleaning-dispatch-runs"): (_limit(50),),
    ("get", "/api/v1/sessions/{sessionId}/speech-optimization-dispatch-runs"): (_limit(50),),
    ("post", "/api/v1/transcriptions"): (_query("format"),),
    ("get", "/api/v1/work"): (
        _query("session_id", "Only the work of this project."),
        _query("kind", "Only these kinds, with commas between them or repeated."),
        _query("state", "Only these states, with commas between them or repeated."),
        _limit(50),
    ),
    ("get", "/api/v1/work/{jobId}/events"): (
        _query("after", "Only events later than this one.", type="integer", minimum=0),
        _limit(200),
        _query("tail", "Only the newest events, this many.", type="integer", minimum=1),
    ),
}

# What the revision in If-Match belongs to, and whether a request goes without it.
_REVISIONS: dict[tuple[str, str], tuple[str, bool]] = {
    ("patch", "/api/v1/generation-segments/{segmentId}"): ("passage", True),
    ("post", "/api/v1/generation-segments/{segmentId}/takes/{takeId}/select"): ("passage", True),
    ("patch", "/api/v1/pronunciations/{entryId}"): ("pronunciation", True),
    ("delete", "/api/v1/pronunciations/{entryId}"): ("pronunciation", True),
    ("patch", "/api/v1/providers/{providerId}"): ("provider", True),
    ("patch", "/api/v1/providers/{providerId}/models/{modelId}"): ("model", True),
    ("put", "/api/v1/sessions/{sessionId}/outcome-plan"): ("outcome plan", True),
    ("delete", "/api/v1/sessions/{sessionId}/sources/{attachmentId}"): ("attachment", True),
    ("patch", "/api/v1/sources/{sourceAssetId}"): ("source", True),
    ("delete", "/api/v1/sources/{sourceAssetId}"): ("source", True),
    ("post", "/api/v1/sources/{sourceAssetId}/restore"): ("source", True),
    # Not needed for a setting that nobody has made yet.
    ("put", "/api/v1/settings/{settingKey}"): ("setting", False),
    # The body can name the revision instead.
    ("patch", "/api/v1/voices/{voiceId}/samples/{sampleId}/transcript"): ("voice", False),
}


def state_parameters(paths: dict[str, Any]) -> None:
    """Name these parameters in the entries of their routes."""
    for (method, path), parameters in _PARAMETERS.items():
        paths[path][method].setdefault("parameters", []).extend(parameters)
    for (method, path), (subject, required) in _REVISIONS.items():
        paths[path][method].setdefault("parameters", []).append(
            {
                "name": "If-Match",
                "in": "header",
                "required": required,
                "description": f"The current revision of the {subject}.",
                "schema": {"type": "string"},
            }
        )
