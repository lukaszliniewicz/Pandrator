"""What changed: one picture of everything, and the stream of events."""

from __future__ import annotations

import json
from typing import Any

from flask import Response, jsonify, request
from sqlalchemy.orm import Session

from pandrator.version import PANDRATOR_VERSION

from ..access.contracts import AccessContext
from ..access.job_policy import require_job_reader
from ..access.session_policy import visible_session_ids_statement
from ..access.session_presentation import session_access_payloads
from ..access.session_queries import list_session_records
from ..access.workspace_policy import readable_workspace_ids
from ..credentials.credentials import redact_inline_secrets
from ..credentials.manager_credential import is_loopback_address as _is_loopback_address
from ..db.models import SessionRecord
from ..http.change_feed import Change, StreamCursor
from ..http.domain_blueprints import DomainBlueprints
from ..http.http_serialization import job_payload as _job_payload
from ..http.http_serialization import job_projects
from ..http.route_context import RouteContext
from ..jobs.work import EventBounds
from .session_payload import session_payload

# When a browser asks again: soon while something is going on, otherwise a little later.
BUSY_RETRY_MS = 1_000
QUIET_RETRY_MS = 2_000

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


def _place(
    supplied: str | None, newest: StreamCursor, bounds: EventBounds
) -> tuple[StreamCursor, str | None]:
    """Where a page goes on, and why it has to read everything again if it cannot."""
    if supplied is None:
        # A new tab subscribes to future changes instead of replaying the
        # complete retained job history.
        return newest, None
    cursor = StreamCursor.parse(supplied)
    if cursor is None:
        return newest, "invalid_cursor"
    if cursor.job_event > bounds.latest:
        return newest, "cursor_ahead"
    if bounds.oldest and cursor.job_event < bounds.oldest - 1:
        return newest, "cursor_expired"
    if not cursor.feed:
        # A page of an earlier version knows of job events only.
        return StreamCursor(cursor.job_event, newest.feed, newest.change), None
    if cursor.feed != newest.feed:
        return newest, "server_restarted"
    return cursor, None


def _changes_to_tell(
    session: Session, access: AccessContext, changes: list[Change]
) -> list[dict[str, Any]]:
    """What this account may hear, as one event for each project."""
    session_ids = {change.session_id for change in changes if change.session_id}
    readable: set[str | None] = set()
    if session_ids:
        readable.update(
            session.scalars(
                visible_session_ids_statement(session, access).where(
                    SessionRecord.id.in_(session_ids)
                )
            )
        )
    # A guest acts for the owner of the link but sees the one project only.
    own = access.actor.user_id if access.actor.principal_kind != "project_link" else None
    workspaces: set[str] = set()
    if any(change.session_id is None and change.workspace_id for change in changes):
        workspaces = readable_workspace_ids(session, access)
    joined: dict[str | None, tuple[set[str], set[str | None]]] = {}
    for change in changes:
        if change.session_id in readable or (
            change.session_id is None
            and (change.user_id == own or change.workspace_id in workspaces)
        ):
            entities, senders = joined.setdefault(change.session_id, (set(), set()))
            entities.update(change.entities)
            senders.add(change.sender)
    return [
        {
            "session_id": session_id,
            "changed_entities": sorted(entities),
            # Two tabs, or a tab and an assistant: then each has something to read.
            "from": senders.pop() if len(senders) == 1 else None,
        }
        for session_id, (entities, senders) in joined.items()
    ]


def _end(cursor: StreamCursor, *, soon: bool) -> str:
    """The close of every answer: how far it goes and when the browser asks again."""
    return (
        f"retry: {BUSY_RETRY_MS if soon else QUIET_RETRY_MS}\n"
        f"id: {cursor}\nevent: stream.cursor\ndata: {{}}\n\n"
    )


def _stream(body: str) -> Response:
    return Response(
        body,
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


def register_event_routes(app: DomainBlueprints, context: RouteContext) -> None:
    services = context.services
    database = services.database
    auth = services.auth
    capability_service = services.capabilities
    work = services.work
    changes = services.changes
    error_response = context.guards.error_response
    require_scope = context.guards.require_scope

    @app.get("/api/v1/events/snapshot")
    @require_scope("app.read")
    def event_snapshot():
        from .session_routes import session_project_memberships

        view = request.args.get("view", "full")
        if view not in {"full", "compact"}:
            return error_response("validation_error", "Unknown event snapshot view.", 422)
        # Capture the cursor before reading resources. Events and changes committed
        # while the snapshot is assembled are replayed after this cursor.
        latest_change = changes.latest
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
                # A number for a page of an earlier version, which goes on with it
                # after an update until somebody loads it again.
                "cursor": bounds.latest,
                "event_cursor": str(StreamCursor(bounds.latest, changes.name, latest_change)),
                "retained_after": bounds.retained_after,
                "sessions": {"items": session_items},
                "jobs": {"items": job_items},
                "capabilities": capability_payload,
            }
        )

    @app.get("/api/v1/events")
    @require_scope("app.read")
    def events():
        """What is new after a page's cursor, and the time to ask again.

        The answer never waits: a held one takes a thread of the server and one of the
        few connections a browser allows, for each open tab.
        """
        access = context.guards.access_context()
        supplied_cursor = request.headers.get("Last-Event-ID", request.args.get("after"))
        # Read before the database: who may hear of a later change is not in there yet,
        # so that one is left for the next answer.
        latest_change = changes.latest
        with database.snapshot_session() as db_session:
            # Prove the subscription before giving out any stream metadata.
            require_job_reader(db_session, access)
            bounds = work.event_bounds_in_session(db_session)
            newest = StreamCursor(bounds.latest, changes.name, latest_change)
            cursor, reset_reason = _place(supplied_cursor, newest, bounds)
            news = changes.after(cursor.change)
            if news is None or reset_reason:
                reset = {"cursor": str(newest), "reason": reset_reason or "cursor_expired"}
                return _stream(
                    f"id: {newest}\n"
                    "event: stream.reset\n"
                    f"data: {json.dumps(reset)}\n\n" + _end(newest, soon=True)
                )
            told = _changes_to_tell(
                db_session, access, [item for item in news if item.number <= latest_change]
            )
            lines, last_event = [], cursor.job_event
            if bounds.latest > cursor.job_event:
                page = work.events_after_in_session(
                    db_session, access, cursor.job_event, bounds=bounds
                )
                last_event = page.next_cursor
                lines = [
                    f"id: {StreamCursor(event.id, changes.name, cursor.change)}\n"
                    f"event: {event.event_type}\n"
                    f"data: {json.dumps(_sse_event_payload(event))}\n\n"
                    for event in page.items
                ]
            # Without an id: a page that loses the connection here is told them again.
            lines += [f"event: data.changed\ndata: {json.dumps(item)}\n\n" for item in told]
            soon = bool(lines) or work.has_active_job_in_session(db_session, access)
        end = _end(StreamCursor(last_event, changes.name, latest_change), soon=soon)
        return _stream("".join(lines) + end)
