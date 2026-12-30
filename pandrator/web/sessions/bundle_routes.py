"""A project as one file: write it and read it in again, also as a job by its name."""

from __future__ import annotations

from flask import jsonify, request
from pydantic import ValidationError
from sqlalchemy import select

from ..access.contracts import ProjectAction
from ..access.job_policy import JobAction, JobNotFound, require_job_access
from ..access.session_policy import require_session_access
from ..accounts.actor_authorization import require_actor_in_session
from ..accounts.administration import PRIVILEGED_JOB_SCOPES, AdministratorRequired
from ..db.models import ApiIdempotency
from ..http.domain_blueprints import DomainBlueprints
from ..http.http_idempotency import MutationIdempotency
from ..http.http_serialization import job_payload as _job_payload
from ..http.http_session_access import require_session_action
from ..http.idempotency import IdempotencyConflict, IdempotencyInProgress
from ..http.route_context import RouteContext
from ..http.schemas import BundleExportRequest, BundleImportRequest, JobCreate
from ..jobs.job_commands import (
    BundleExportJobPayload,
    enqueue_bundle_export_in_session,
    enqueue_bundle_import_in_session,
    enqueue_diagnostic_in_session,
    parse_diagnostic_payload,
)


def register_bundle_routes(app: DomainBlueprints, context: RouteContext) -> None:
    services = context.services
    database = services.database
    jobs = services.jobs
    chunk_uploads = services.chunk_uploads
    error_response = context.guards.error_response
    inline_credential_error = context.guards.inline_credential_error
    require_scope = context.guards.require_scope
    idempotency = MutationIdempotency(context)
    mutation_idempotency_key = idempotency.require_key
    idempotency_failure = idempotency.failure
    replay_idempotency = idempotency.replay

    def authorize_job_submission(db_session, access, kind):
        privileged = PRIVILEGED_JOB_SCOPES.get(kind)
        scopes = {"app.admin"} | set(privileged or ())
        if kind in {"noop", "session.bundle.export"}:
            scopes.add("app.run")
        try:
            require_actor_in_session(
                db_session,
                access.actor,
                required_scopes=scopes,
                require_admin=True,
            )
        except PermissionError:
            if privileged is not None:
                raise AdministratorRequired() from None
            raise

    def bundle_replay_job(db_session, access, job_id, *, session_id=None):
        saved = require_job_access(db_session, access, job_id, JobAction.RUN)
        if (
            saved.kind != "session.bundle.export"
            or saved.session_id is None
            or (session_id is not None and saved.session_id != session_id)
        ):
            raise JobNotFound()
        return saved

    def bundle_export_response(command, *, max_attempts=1, raw_submission=False):
        access = context.guards.access_context()
        key, key_error = mutation_idempotency_key()
        if key_error is not None:
            return key_error
        canonical = {**command.model_dump(mode="json"), "max_attempts": max_attempts}
        try:
            with database.immediate_session() as db_session:
                if raw_submission:
                    authorize_job_submission(db_session, access, "session.bundle.export")
                require_session_access(db_session, access, command.session_id, ProjectAction.RUN)
                reservation = None
                if key is not None:
                    try:
                        services.idempotency.validate_key(key)
                    except ValueError as error:
                        return idempotency_failure(error)
                    existing = db_session.execute(
                        select(ApiIdempotency.resource_kind, ApiIdempotency.resource_id).where(
                            ApiIdempotency.principal_subject == access.actor.subject,
                            ApiIdempotency.operation_id == "exportSessionBundle",
                            ApiIdempotency.idempotency_key == key,
                        )
                    ).one_or_none()
                    if existing is not None:
                        if existing.resource_kind != "job" or not existing.resource_id:
                            raise JobNotFound()
                        bundle_replay_job(db_session, access, existing.resource_id)
                    reservation = services.idempotency.begin(
                        db_session,
                        principal=idempotency.principal(),
                        operation_id="exportSessionBundle",
                        idempotency_key=key,
                        payload=canonical,
                    )
                    if reservation.replayed:
                        bundle_replay_job(
                            db_session,
                            access,
                            reservation.record.resource_id,
                            session_id=command.session_id,
                        )
                        return replay_idempotency(reservation)
                job = enqueue_bundle_export_in_session(
                    db_session,
                    access,
                    jobs,
                    command,
                    max_attempts=max_attempts,
                )
                result = _job_payload(job)
                if reservation is not None:
                    services.idempotency.complete(
                        db_session,
                        reservation,
                        response=result,
                        status_code=202,
                        resource_kind="job",
                        resource_id=job.id,
                    )
        except KeyError:
            return error_response("not_found", "Project or bundle job not found.", 404)
        except (IdempotencyConflict, IdempotencyInProgress) as error:
            return idempotency_failure(error)
        except ValueError as error:
            return error_response("job_conflict", str(error), 409)
        return jsonify(result), 202

    @app.post("/api/v1/sessions/<session_id>/bundle")
    @require_scope("app.run")
    @require_session_action(context, ProjectAction.RUN)
    def session_bundle_export(session_id: str):
        payload = BundleExportRequest.model_validate(request.get_json(silent=True) or {})
        return bundle_export_response(
            BundleExportJobPayload(session_id=session_id, include_sources=payload.include_sources)
        )

    @app.post("/api/v1/session-bundles/import")
    @require_scope("app.run")
    def session_bundle_import():
        payload = BundleImportRequest.model_validate(request.get_json(silent=True) or {})
        source_artifact_id = payload.source_artifact_id or ""
        if payload.upload_id is not None:
            try:
                upload_status = chunk_uploads.status(payload.upload_id)
            except KeyError:
                return error_response("not_found", "Upload not found.", 404)
            except ValueError as error:
                return error_response("upload_conflict", str(error), 409)
            source_artifact_id = (upload_status["result"] or {}).get("artifact_id")
            if not source_artifact_id:
                return error_response(
                    "upload_incomplete", "Finish the upload before importing it.", 409
                )
        try:
            with database.immediate_session() as db_session:
                job = enqueue_bundle_import_in_session(
                    db_session,
                    context.guards.access_context(),
                    jobs,
                    source_artifact_id=source_artifact_id,
                    name=payload.name,
                )
        except KeyError:
            return error_response("not_found", "Bundle artifact not found.", 404)
        return jsonify(_job_payload(job)), 202

    @app.post("/api/v1/jobs")
    @require_scope("app.admin")
    def job_create():
        payload = JobCreate.model_validate(request.get_json(silent=True) or {})
        if rejected := inline_credential_error(payload.payload):
            return rejected
        if payload.kind == "session.bundle.export":
            body = dict(payload.payload)
            if payload.session_id is not None:
                body.setdefault("session_id", payload.session_id)
            command = BundleExportJobPayload.model_validate(body)
            if payload.session_id is not None and payload.session_id.strip() != command.session_id:
                return error_response(
                    "validation_error",
                    "This request does not belong to this project. Reload the page and try again.",
                    422,
                )
            return bundle_export_response(
                command,
                max_attempts=payload.max_attempts,
                raw_submission=True,
            )
        access = context.guards.access_context()
        try:
            with database.immediate_session() as db_session:
                authorize_job_submission(db_session, access, payload.kind)
                if payload.kind != "noop":
                    return error_response(
                        "job_operation_required",
                        "Use the workflow, generation, voice, sound or model endpoint for this job.",
                        422,
                        {
                            "kind": payload.kind,
                            "supported_kinds": ["noop", "session.bundle.export"],
                        },
                    )
                command = parse_diagnostic_payload(payload.payload)
                job = enqueue_diagnostic_in_session(
                    db_session,
                    access,
                    jobs,
                    command,
                    session_id=payload.session_id,
                    max_attempts=payload.max_attempts,
                )
                result = _job_payload(job)
        except KeyError:
            return error_response("not_found", "Project not found.", 404)
        except ValidationError:
            raise
        except ValueError as error:
            return error_response("job_conflict", str(error), 409)
        return jsonify(result), 202
