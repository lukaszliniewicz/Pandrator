"""The pages of a PDF, and edits to it."""

from __future__ import annotations

from flask import jsonify, request

from ..access.artifact_policy import ArtifactNotFound, require_artifact_access
from ..access.contracts import AccessDenied, ProjectAction
from ..accounts.execution_actor import execution_actor_scope
from ..http.domain_blueprints import DomainBlueprints
from ..http.http_serialization import job_payload as _job_payload
from ..http.http_session_access import require_session_action
from ..http.route_context import RouteContext
from ..http.schemas import PdfEditRequest


def register_pdf_routes(app: DomainBlueprints, context: RouteContext) -> None:
    services = context.services
    paths = services.paths
    database = services.database
    jobs = services.jobs
    error_response = context.guards.error_response
    require_scope = context.guards.require_scope

    @app.get("/api/v1/artifacts/<artifact_id>/pdf")
    @require_scope("app.read")
    def pdf_metadata(artifact_id: str):
        from .pdf_editor import inspect_pdf

        access = context.guards.access_context()
        try:
            with database.snapshot_session() as db_session:
                artifact = require_artifact_access(db_session, access, artifact_id)
                if artifact.state == "deleted":
                    raise ArtifactNotFound()
                path = paths.managed_path(artifact.relative_path)
                if path.suffix.lower() != ".pdf" or not path.is_file():
                    return error_response("invalid_pdf", "Artifact is not an available PDF.", 422)
                first_page_side = request.args.get("first_page_side", "right")
                try:
                    return jsonify(inspect_pdf(path, first_page_side=first_page_side))
                except (ValueError, RuntimeError) as error:
                    return error_response("invalid_pdf", str(error), 422)
        except ArtifactNotFound:
            return error_response("not_found", "Artifact not found.", 404)

    @app.post("/api/v1/sessions/<session_id>/pdf/apply")
    @require_scope("app.run")
    @require_session_action(context, ProjectAction.RUN)
    def pdf_apply(session_id: str):
        from ..access.pdf_edit_policy import require_pdf_edit_access

        payload = PdfEditRequest.model_validate(request.get_json(silent=True) or {})
        access = context.guards.access_context()
        try:
            with database.immediate_session() as db_session, execution_actor_scope(access.actor):
                source = require_pdf_edit_access(db_session, session_id, payload.source_artifact_id)
                if source is None:
                    raise AccessDenied()
                job = jobs.enqueue_in_session(
                    db_session,
                    "pdf.apply_edits",
                    {
                        "session_id": session_id,
                        "source_artifact_id": payload.source_artifact_id,
                        "plan": payload.model_dump(exclude={"source_artifact_id"}),
                    },
                    session_id=session_id,
                    workspace_id=source.workspace_id,
                    project_id=source.target_project_id,
                )
        except KeyError:
            return error_response("not_found", "Source artifact not found.", 404)
        return jsonify(_job_payload(job)), 202
