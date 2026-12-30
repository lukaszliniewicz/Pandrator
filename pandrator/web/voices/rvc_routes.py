"""Voice conversion: its models, and one recording at a time."""

from __future__ import annotations

from flask import jsonify, request

from ..access.local_tools_policy import (
    LocalToolOperation,
    require_local_tool_inputs,
    require_local_tool_workspace,
)
from ..http.domain_blueprints import DomainBlueprints
from ..http.http_serialization import job_payload as _job_payload
from ..http.route_context import RouteContext
from ..http.schemas import RvcConvertRequest, RvcModelUploadRequest
from ..jobs.job_inputs import artifact_job_ownership


def register_rvc_routes(app: DomainBlueprints, context: RouteContext) -> None:
    services = context.services
    database = services.database
    jobs = services.jobs
    sessions = services.sessions
    artifacts = services.artifacts
    error_response = context.guards.error_response
    inline_credential_error = context.guards.inline_credential_error
    require_scope = context.guards.require_scope

    @app.get("/api/v1/rvc/models")
    @require_scope("app.read")
    def rvc_model_list():
        from pandrator.logic import rvc_handler

        with database.snapshot_session() as db_session:
            require_local_tool_workspace(db_session, LocalToolOperation.RVC_READ)
        available = rvc_handler.is_rvc_available()
        return jsonify(
            {
                "available": available,
                "items": rvc_handler.get_rvc_models() if available else [],
            }
        )

    @app.post("/api/v1/rvc/models")
    @require_scope("app.write")
    def rvc_model_upload():
        with database.snapshot_session() as db_session:
            workspace_id = require_local_tool_workspace(
                db_session, LocalToolOperation.RVC_MODEL_WRITE
            )
        payload = RvcModelUploadRequest.model_validate(request.get_json(silent=True) or {})
        with database.snapshot_session() as db_session:
            require_local_tool_inputs(
                db_session,
                LocalToolOperation.RVC_MODEL_WRITE,
                artifact_ids=[payload.pth_artifact_id, payload.index_artifact_id],
                workspace_id=workspace_id,
            )
        for artifact_id in (payload.pth_artifact_id, payload.index_artifact_id):
            try:
                _record, source = artifacts.resolve(artifact_id)
            except KeyError:
                return error_response("not_found", "An RVC upload artifact was not found.", 404)
            if not source.is_file():
                return error_response("artifact_missing", "An RVC upload artifact is missing.", 410)
        with database.immediate_session() as db_session:
            require_local_tool_inputs(
                db_session,
                LocalToolOperation.RVC_MODEL_WRITE,
                artifact_ids=[payload.pth_artifact_id, payload.index_artifact_id],
                workspace_id=workspace_id,
            )
            owner = artifact_job_ownership(
                db_session,
                [payload.pth_artifact_id, payload.index_artifact_id],
                project_scoped=False,
            )
            job = jobs.enqueue_in_session(
                db_session,
                "rvc.model.upload",
                payload.model_dump(),
                workspace_id=owner.workspace_id,
                resource_keys=["service:rvc"],
            )
        return jsonify(_job_payload(job)), 202

    @app.post("/api/v1/rvc/convert")
    @require_scope("app.run")
    def rvc_convert():
        with database.snapshot_session() as db_session:
            workspace_id = require_local_tool_workspace(db_session, LocalToolOperation.RVC_CONVERT)
        payload = RvcConvertRequest.model_validate(request.get_json(silent=True) or {})
        if rejected := inline_credential_error(payload.settings):
            return rejected
        if rejected := context.guards.connection_scope_error(
            payload.settings, where="rvc_convert", workspace_id=workspace_id
        ):
            return rejected
        with database.snapshot_session() as db_session:
            require_local_tool_inputs(
                db_session,
                LocalToolOperation.RVC_CONVERT,
                artifact_ids=[payload.source_artifact_id],
                session_id=payload.session_id,
                workspace_id=workspace_id,
            )
        try:
            artifacts.resolve(payload.source_artifact_id)
            if payload.session_id:
                sessions.get(payload.session_id)
        except KeyError:
            return error_response(
                "not_found",
                "The requested project or source artifact was not found.",
                404,
            )
        with database.immediate_session() as db_session:
            require_local_tool_inputs(
                db_session,
                LocalToolOperation.RVC_CONVERT,
                artifact_ids=[payload.source_artifact_id],
                session_id=payload.session_id,
                workspace_id=workspace_id,
            )
            owner = artifact_job_ownership(
                db_session, [payload.source_artifact_id], session_id=payload.session_id
            )
            job = jobs.enqueue_in_session(
                db_session,
                "rvc.convert",
                payload.model_dump(),
                session_id=payload.session_id,
                workspace_id=owner.workspace_id,
                project_id=owner.project_id,
                resource_keys=["service:rvc", "gpu:default"],
            )
        return jsonify(_job_payload(job)), 202
