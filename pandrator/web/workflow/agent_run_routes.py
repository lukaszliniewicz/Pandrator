"""The steps of a language model that wait for a person."""

from __future__ import annotations

from flask import jsonify, request
from sqlalchemy import select

from ..access.agent_run_policy import require_current_agent_run_access
from ..access.contracts import ProjectAction
from ..access.current_session_policy import require_current_session_access
from ..db.models import AgentRun, AgentStep
from ..http.domain_blueprints import DomainBlueprints
from ..http.http_serialization import model_payload as _model_dict
from ..http.http_session_access import require_session_action
from ..http.route_context import RouteContext
from ..http.schemas import AgentRunCreateRequest
from ..jobs.agent_run_commands import AgentRunAdmissionError, AgentRunStateError
from .workflow_resolution import STAGE_SETTING_SECTIONS


def register_agent_run_routes(app: DomainBlueprints, context: RouteContext) -> None:
    services = context.services
    database = services.database
    error_response = context.guards.error_response
    inline_credential_error = context.guards.inline_credential_error
    require_scope = context.guards.require_scope

    @app.get("/api/v1/sessions/<session_id>/agent-runs")
    @require_scope("app.read")
    def agent_run_list(session_id: str):
        with database.session() as db_session:
            require_current_session_access(db_session, session_id, ProjectAction.READ)
            statement = select(AgentRun).where(AgentRun.session_id == session_id)
            requested_kind = str(request.args.get("kind") or "").strip()
            if requested_kind:
                statement = statement.where(AgentRun.kind == requested_kind)
            records = list(db_session.scalars(statement.order_by(AgentRun.created_at.desc())).all())
            return jsonify(
                {
                    "items": [
                        _model_dict(
                            item,
                            (
                                "id",
                                "kind",
                                "session_id",
                                "source_artifact_id",
                                "result_artifact_id",
                                "job_id",
                                "status",
                                "source_content_hash",
                                "settings_hash",
                                "checkpoint_revision",
                                "error_message",
                                "settings_json",
                                "created_at",
                                "updated_at",
                            ),
                        )
                        for item in records
                    ]
                }
            )

    @app.post("/api/v1/sessions/<session_id>/agent-runs")
    @require_scope("app.run")
    @require_session_action(context, ProjectAction.RUN)
    def agent_run_create(session_id: str):
        payload = AgentRunCreateRequest.model_validate(request.get_json(silent=True) or {})
        if rejected := inline_credential_error(payload.settings):
            return rejected
        if rejected := context.guards.connection_scope_error(
            payload.settings,
            where="agent_run",
            workspace_id=None,
            session_id=session_id,
            flat_sections=STAGE_SETTING_SECTIONS["clean_source"],
        ):
            return rejected
        try:
            result = services.agent_runs.create(
                session_id, payload.source_artifact_id, payload.settings
            )
        except KeyError:
            return error_response("not_found", "Project or source artifact not found.", 404)
        except AgentRunAdmissionError as error:
            return error_response(error.code, str(error), error.status)
        return jsonify(result), 202

    @app.get("/api/v1/agent-runs/<run_id>/steps")
    @require_scope("app.read")
    def agent_step_list(run_id: str):
        with database.session() as db_session:
            try:
                require_current_agent_run_access(db_session, run_id, ProjectAction.READ)
            except KeyError:
                return error_response("not_found", "Agentic cleaning run not found.", 404)
            records = list(
                db_session.scalars(
                    select(AgentStep)
                    .where(AgentStep.agent_run_id == run_id)
                    .order_by(AgentStep.ordinal)
                ).all()
            )
            return jsonify(
                {
                    "items": [
                        _model_dict(
                            item,
                            (
                                "id",
                                "agent_run_id",
                                "ordinal",
                                "unit_key",
                                "input_hash",
                                "phase",
                                "status",
                                "summary",
                                "input_json",
                                "output_json",
                                "cost_usd",
                                "created_at",
                                "updated_at",
                            ),
                        )
                        for item in records
                    ]
                }
            )

    @app.post("/api/v1/agent-runs/<run_id>/resume")
    @require_scope("app.run")
    def agent_run_resume(run_id: str):
        try:
            result = services.agent_runs.resume(run_id)
        except KeyError:
            return error_response("not_found", "Agentic operation not found.", 404)
        except AgentRunStateError as error:
            return error_response("invalid_state", str(error), 409)
        return jsonify(result), 202

    @app.post("/api/v1/agent-runs/<run_id>/accept")
    @require_scope("app.write")
    def agent_run_accept(run_id: str):
        try:
            result = services.agent_runs.accept(run_id)
        except KeyError:
            return error_response("not_found", "Agentic cleaning run not found.", 404)
        except AgentRunStateError as error:
            return error_response("invalid_state", str(error), 409)
        return jsonify(result)
