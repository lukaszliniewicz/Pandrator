"""What changed: one picture of everything, and the stream of events."""

from __future__ import annotations

import json
import time
from typing import Any

from flask import Response, jsonify, request

from pandrator.version import PANDRATOR_VERSION

from ..access.contracts import AccessDenied
from ..access.job_policy import job_visibility_clause
from ..access.session_presentation import session_access_payloads
from ..access.session_queries import list_session_records
from ..credentials.credentials import redact_inline_secrets
from ..credentials.manager_credential import is_loopback_address as _is_loopback_address
from ..http.domain_blueprints import DomainBlueprints
from ..http.http_serialization import job_payload as _job_payload
from ..http.http_serialization import job_projects
from ..http.route_context import RouteContext
from .session_payload import session_payload

SSE_EVENT_FIELDS = {
    "job_kind",
    "session_id",
    "workflow_run_id",
    "generation_run_id",
    "output_assembly_id",
    "source_id",
    "source_asset_id",
    "source_artifact_id",
    "artifact_id",
    "agent_run_id",
    "training_id",
    "training_run_id",
    "voice_id",
    "sample_id",
    "upload_id",
    "document_id",
    "model_id",
    "status",
    "progress",
    "detail",
    "code",
    "reason",
    "retry_after_ms",
    "changed_entities",
}


def _sse_event_payload(event) -> dict[str, Any]:
    """Project a durable event onto the small, secret-free browser contract."""
    source = event.data if isinstance(event.data, dict) else {}
    payload = {key: source[key] for key in SSE_EVENT_FIELDS if key in source}
    payload["job_id"] = event.work_id
    payload["created_at"] = event.created_at.isoformat()
    return redact_inline_secrets(payload)


def register_event_routes(app: DomainBlueprints, context: RouteContext) -> None:
    services = context.services
    database = services.database
    auth = services.auth
    capability_service = services.capabilities
    work = services.work
    error_response = context.guards.error_response
    require_scope = context.guards.require_scope

    @app.get("/api/v1/events/snapshot")
    @require_scope("app.read")
    def event_snapshot():
        from .session_routes import session_project_memberships

        view = request.args.get("view", "full")
        if view not in {"full", "compact"}:
            return error_response("validation_error", "Unknown event snapshot view.", 422)
        # Capture the cursor before reading resources. Events committed while
        # the snapshot is assembled are replayed after this cursor.
        local_mode = _is_loopback_address(request.remote_addr)
        host_visible = context.guards.caller_sees_the_host()
        capability_payload = capability_service.get(
            local_mode=local_mode, host_visible=host_visible
        )
        capability_payload["application"] = {"version": PANDRATOR_VERSION}
        with database.snapshot_session() as db_session:
            access = context.guards.access_context()
            bounds = work.event_bounds_in_session(db_session)
            items = work.diagnostic_list_in_session(
                db_session, access, 40, include_details=view != "compact"
            )
            waiting_for_jobs = work.waiting_for_jobs_in_session(
                db_session, context.guards.access_context(), items
            )
            projects = job_projects(database, items, db_session=db_session)
            run_ids = work.run_ids_in_session(db_session, items)
            session_items = [
                session_payload(item) for item in list_session_records(db_session, access)
            ]
            memberships = session_project_memberships(
                database, [item["id"] for item in session_items], db_session=db_session
            )
            metadata = (
                session_access_payloads(db_session, access, [item["id"] for item in session_items])
                if auth.collaboration_enabled()
                else {}
            )
            for item in session_items:
                item["translation_project"] = memberships.get(item["id"])
                item.update(metadata.get(item["id"], {}))
            job_items = [
                _job_payload(
                    item,
                    include_details=view != "compact",
                    waiting_for_job=waiting_for_jobs.get(item.id),
                    project=projects.get(item.id),
                    generation_run_id=run_ids.get(item.id),
                )
                for item in items
            ]
        return jsonify(
            {
                "cursor": bounds.latest,
                "retained_after": bounds.retained_after,
                "sessions": {"items": session_items},
                "jobs": {"items": job_items},
                "capabilities": capability_payload,
            }
        )

    @app.get("/api/v1/events")
    @require_scope("app.read")
    def events():
        access = context.guards.access_context()
        with database.snapshot_session() as db_session:
            # Prove the subscription before yielding any stream metadata.
            job_visibility_clause(db_session, access)
            bounds = work.event_bounds_in_session(db_session)
        supplied_cursor = request.headers.get("Last-Event-ID")
        if supplied_cursor is None:
            supplied_cursor = request.args.get("after")
        reset_reason: str | None = None
        if supplied_cursor is None:
            # A new tab subscribes to future changes instead of replaying the
            # complete retained job history.
            cursor = bounds.latest
        else:
            try:
                cursor = max(0, int(supplied_cursor))
            except (TypeError, ValueError):
                cursor = bounds.latest
                reset_reason = "invalid_cursor"
            if cursor > bounds.latest:
                cursor = bounds.latest
                reset_reason = "cursor_ahead"
            elif bounds.oldest and cursor < bounds.oldest - 1:
                cursor = bounds.latest
                reset_reason = "cursor_expired"

        def stream():
            nonlocal cursor, reset_reason
            if reset_reason:
                yield (
                    f"id: {cursor}\n"
                    "event: stream.reset\n"
                    f"data: {json.dumps({'cursor': cursor, 'reason': reset_reason})}\n\n"
                )
                reset_reason = None
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                try:
                    with database.snapshot_session() as db_session:
                        page = work.events_after_in_session(db_session, access, cursor)
                        retained = work.event_bounds_in_session(db_session)
                except AccessDenied:
                    return
                if retained.oldest and cursor < retained.oldest - 1:
                    cursor = retained.latest
                    yield (
                        f"id: {cursor}\n"
                        "event: stream.reset\n"
                        f"data: {json.dumps({'cursor': cursor, 'reason': 'cursor_expired'})}\n\n"
                    )
                    continue
                new_events = page.items
                if new_events:
                    last_visible_id = cursor
                    for event in new_events:
                        cursor = event.id
                        last_visible_id = event.id
                        payload = _sse_event_payload(event)
                        yield (
                            f"id: {event.id}\n"
                            f"event: {event.event_type}\n"
                            f"data: {json.dumps(payload)}\n\n"
                        )
                    cursor = page.next_cursor
                    if cursor > last_visible_id:
                        # Advance the browser reconnect cursor without exposing
                        # worker log records to every open tab.
                        yield (f"id: {cursor}\nevent: stream.cursor\ndata: {{}}\n\n")
                elif page.next_cursor > cursor:
                    cursor = page.next_cursor
                    yield (f"id: {cursor}\nevent: stream.cursor\ndata: {{}}\n\n")
                else:
                    yield ": heartbeat\n\n"
                time.sleep(1)
            # This stream has had its time: come back at once. A browser waits 3 to
            # 5 seconds by itself, and progress stood still for as long.
            yield "retry: 500\n\n"

        return Response(
            stream(),
            mimetype="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )
