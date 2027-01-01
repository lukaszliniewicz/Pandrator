"""Jobs and the work they stand for: lists, one of them, its log, stopping it."""

from __future__ import annotations

import base64
import binascii
from datetime import datetime

from flask import g, jsonify, request

from ..access.contracts import ProjectAction
from ..access.job_policy import JobAction
from ..credentials.credentials import redact_inline_secrets
from ..db.model_base import as_utc
from ..http.domain_blueprints import DomainBlueprints
from ..http.http_serialization import job_payload as _job_payload
from ..http.http_serialization import job_projects
from ..http.http_session_access import require_session_action
from ..http.idempotency import IdempotencyConflict, IdempotencyInProgress
from ..http.route_context import RouteContext


def _cursor(job) -> str:
    place = f"{as_utc(job.created_at).isoformat()}|{job.id}"
    return base64.urlsafe_b64encode(place.encode()).decode()


def _cursor_place(cursor: str) -> tuple[datetime, str]:
    """Raise ValueError for anything this list did not hand out."""
    try:
        moment, job_id = base64.urlsafe_b64decode(cursor.encode()).decode().split("|", 1)
        created_at = as_utc(datetime.fromisoformat(moment))
    except (binascii.Error, UnicodeError, OverflowError) as error:
        raise ValueError("Unreadable cursor.") from error
    if not job_id:
        raise ValueError("Unreadable cursor.")
    return created_at.replace(tzinfo=None), job_id


def register_job_routes(app: DomainBlueprints, context: RouteContext) -> None:
    services = context.services
    database = services.database
    jobs = services.jobs
    work = services.work
    error_response = context.guards.error_response
    require_scope = context.guards.require_scope

    @app.get("/api/v1/jobs")
    @require_scope("app.read")
    def job_list():
        view = request.args.get("view", "full")
        if view not in {"full", "compact"}:
            return error_response("validation_error", "Unknown job list view.", 422)
        cursor = request.args.get("cursor")
        try:
            after = _cursor_place(cursor) if cursor is not None else None
        except ValueError:
            return error_response(
                "validation_error",
                "This page of the list can no longer be read. Reload the page.",
                422,
            )
        limit = max(1, min(request.args.get("limit", 100, type=int), 500))
        session_id = request.args.get("session_id")
        kind = request.args.get("kind")
        with database.snapshot_session() as db_session:
            # One more than asked for tells whether another page follows.
            items = work.diagnostic_list_in_session(
                db_session,
                context.guards.access_context(),
                limit + 1,
                session_id=session_id,
                kind=kind,
                include_details=view != "compact",
                after=after,
            )
            next_cursor = _cursor(items[limit - 1]) if len(items) > limit else None
            items = items[:limit]
            counts = work.diagnostic_counts_in_session(
                db_session,
                context.guards.access_context(),
                session_id=session_id,
                kind=kind,
            )
            waiting_for_jobs = work.waiting_for_jobs_in_session(
                db_session, context.guards.access_context(), items
            )
            projects = job_projects(database, items, db_session=db_session)
            run_ids = work.run_ids_in_session(db_session, items)
            return jsonify(
                {
                    "items": [
                        _job_payload(
                            item,
                            include_details=view != "compact",
                            waiting_for_job=waiting_for_jobs.get(item.id),
                            project=projects.get(item.id),
                            generation_run_id=run_ids.get(item.id),
                        )
                        for item in items
                    ],
                    "next_cursor": next_cursor,
                    "counts": counts,
                }
            )

    @app.get("/api/v1/jobs/<job_id>")
    @require_scope("app.read")
    def job_get(job_id: str):
        try:
            with database.snapshot_session() as db_session:
                job = work.diagnostic_get_in_session(
                    db_session, context.guards.access_context(), job_id
                )
                waiting_for_jobs = work.waiting_for_jobs_in_session(
                    db_session, context.guards.access_context(), [job]
                )
                projects = job_projects(database, [job], db_session=db_session)
                return jsonify(
                    _job_payload(
                        job,
                        waiting_for_job=waiting_for_jobs.get(job.id),
                        project=projects.get(job.id),
                    )
                )
        except KeyError:
            return error_response("not_found", "Job not found.", 404)

    @app.get("/api/v1/jobs/<job_id>/logs")
    @require_scope("app.read")
    def job_logs(job_id: str):
        """Return the job's durable event and captured worker-log timeline."""
        try:
            with database.snapshot_session() as db_session:
                events, truncated = work.diagnostic_events_in_session(
                    db_session,
                    context.guards.access_context(),
                    job_id,
                    request.args.get("limit", 1000, type=int),
                    include_progress=request.args.get("include_progress") == "true",
                )
                payload = [
                    redact_inline_secrets(
                        {
                            "id": event.id,
                            "event_type": event.event_type,
                            "payload_json": event.payload_json,
                            "created_at": as_utc(event.created_at).isoformat(),
                        }
                    )
                    for event in events
                ]
        except KeyError:
            return error_response("not_found", "Job not found.", 404)
        return jsonify({"items": payload, "truncated": truncated})

    def _query_values(name: str) -> tuple[str, ...]:
        values: list[str] = []
        for supplied in request.args.getlist(name):
            values.extend(item.strip() for item in str(supplied).split(",") if item.strip())
        return tuple(values)

    @app.get("/api/v1/work")
    @require_scope("app.read")
    def work_list():
        with database.snapshot_session() as db_session:
            items = work.list_in_session(
                db_session,
                context.guards.access_context(),
                session_id=str(request.args.get("session_id") or "").strip() or None,
                kinds=_query_values("kind"),
                states=_query_values("state"),
                limit=request.args.get("limit", 50, type=int) or 50,
            )
            payload = [item.model_dump(mode="json") for item in items]
        return jsonify(
            {
                "schema_version": "1",
                "items": payload,
            }
        )

    @app.get("/api/v1/work/<job_id>")
    @require_scope("app.read")
    def work_get(job_id: str):
        try:
            with database.snapshot_session() as db_session:
                return jsonify(
                    work.get_in_session(
                        db_session, context.guards.access_context(), job_id
                    ).model_dump(mode="json")
                )
        except KeyError:
            return error_response("not_found", "Work item not found.", 404)

    @app.get("/api/v1/generation-operations/<operation_id>")
    @require_scope("app.read")
    def generation_operation_get(operation_id: str):
        from .generation_operations import get_generation_operation

        include = request.args.get("include_coverage", "true")
        if include not in {"true", "false"}:
            return error_response("validation_error", "include_coverage must be true or false", 422)
        try:
            return jsonify(
                get_generation_operation(
                    work,
                    operation_id,
                    include_coverage=include == "true",
                    context=context.guards.access_context(),
                )
            )
        except KeyError:
            return error_response("not_found", "Generation operation not found.", 404)
        except ValueError as error:
            return error_response("validation_error", str(error), 422)

    @app.get("/api/v1/generation-runs/<run_id>/coverage")
    @require_scope("app.read")
    @require_session_action(context, ProjectAction.READ, resource="run")
    def generation_run_coverage_get(run_id: str):
        from .generation_operations import get_generation_run_coverage

        side = request.args.get("audio_version_side", "after")
        if side not in {"before", "after"}:
            return error_response(
                "validation_error", "audio_version_side must be before or after", 422
            )
        try:
            return jsonify(
                get_generation_run_coverage(
                    database, run_id, audio_version_side="before" if side == "before" else "after"
                )
            )
        except KeyError:
            return error_response("not_found", "Generation run not found.", 404)
        except ValueError as error:
            return error_response("validation_error", str(error), 422)

    @app.get("/api/v1/work/<job_id>/events")
    @require_scope("app.read")
    def work_events(job_id: str):
        try:
            with database.snapshot_session() as db_session:
                page = work.events_in_session(
                    db_session,
                    context.guards.access_context(),
                    job_id,
                    after=request.args.get("after", 0, type=int) or 0,
                    limit=request.args.get("limit", 200, type=int) or 200,
                    tail=request.args.get("tail", 0, type=int) or 0,
                )
        except KeyError:
            return error_response("not_found", "Work item not found.", 404)
        return jsonify(page.model_dump(mode="json"))

    @app.post("/api/v1/work/<job_id>/cancel")
    @require_scope("app.cancel")
    def work_cancel(job_id: str):
        principal = context.guards.principal()
        if principal is None:
            return error_response(
                "authentication_required",
                "Authentication is required.",
                401,
            )
        try:
            with database.immediate_session() as db_session:
                access = context.guards.access_context()
                work.diagnostic_get_in_session(db_session, access, job_id, action=JobAction.CANCEL)
                reservation = services.idempotency.begin(
                    db_session,
                    principal=principal,
                    operation_id="cancelWork",
                    idempotency_key=request.headers.get("Idempotency-Key"),
                    payload={"work_id": job_id},
                )
                if reservation.replayed:
                    replay = reservation.response
                    assert replay is not None
                    payload, status_code = replay
                    response = jsonify(payload)
                    response.status_code = status_code
                    response.headers["Idempotency-Replayed"] = "true"
                    return response
                payload = work.cancel_authorized_in_session(
                    db_session,
                    access,
                    job_id,
                ).model_dump(mode="json")
                services.idempotency.complete(
                    db_session,
                    reservation,
                    response=payload,
                    status_code=200,
                    resource_kind="work",
                    resource_id=job_id,
                )
            g.audit_resource_kind = "work"
            g.audit_resource_id = job_id
            return jsonify(payload)
        except KeyError:
            return error_response("not_found", "Work item not found.", 404)
        except ValueError as error:
            return error_response(
                "idempotency_key_required",
                str(error),
                400,
            )
        except IdempotencyConflict as error:
            return error_response(error.code, str(error), 409)
        except IdempotencyInProgress as error:
            return error_response(
                error.code,
                str(error),
                409,
                {"retryable": True},
            )

    @app.post("/api/v1/jobs/<job_id>/cancel")
    @require_scope("app.cancel")
    def job_cancel(job_id: str):
        try:
            with database.immediate_session() as db_session:
                work.diagnostic_get_in_session(
                    db_session,
                    context.guards.access_context(),
                    job_id,
                    action=JobAction.CANCEL,
                )
                return jsonify(_job_payload(jobs.request_cancel_in_session(db_session, job_id)))
        except KeyError:
            return error_response("not_found", "Job not found.", 404)
