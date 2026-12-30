"""What a project is to make: the stages it goes through."""

from __future__ import annotations

from flask import jsonify, request

from ..http.domain_blueprints import DomainBlueprints
from ..http.route_context import RouteContext
from ..http.schemas import OutcomePlanUpdate
from ..settings.settings_policy import RevisionConflict as WorkspaceRevisionConflict


def register_outcome_plan_routes(app: DomainBlueprints, context: RouteContext) -> None:
    services = context.services
    outcome_plans = services.outcome_plans
    error_response = context.guards.error_response

    @app.get("/api/v1/sessions/<session_id>/outcome-plan")
    @context.guards.require_scope("app.read")
    def outcome_plan_get(session_id: str):
        try:
            result = outcome_plans.get(session_id)
        except KeyError:
            return error_response("not_found", "Project not found.", 404)
        response = jsonify(result)
        response.headers["ETag"] = f'"{result["revision"]}"'
        return response

    @app.put("/api/v1/sessions/<session_id>/outcome-plan")
    @context.guards.require_scope("app.write")
    def outcome_plan_put(session_id: str):
        payload = OutcomePlanUpdate.model_validate(request.get_json(silent=True) or {})
        raw_etag = request.headers.get("If-Match", "").strip('W/" ')
        try:
            expected = int(raw_etag)
        except ValueError:
            return error_response(
                "precondition_required",
                "If-Match must contain the current outcome-plan revision.",
                428,
            )
        try:
            result = outcome_plans.update(session_id, expected, payload.value)
        except KeyError:
            return error_response("not_found", "Project not found.", 404)
        except WorkspaceRevisionConflict as error:
            return error_response("revision_conflict", str(error), 409)
        response = jsonify(result)
        response.headers["ETag"] = f'"{result["revision"]}"'
        return response
