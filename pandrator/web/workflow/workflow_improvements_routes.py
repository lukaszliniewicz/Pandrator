"""Bounded inspection endpoints shared by subtitle review and MCP."""

from __future__ import annotations

from flask import jsonify, request

from ..dispatch.dispatch_preview import get_dispatch_preview
from ..http.domain_blueprints import DomainBlueprints
from ..http.idempotency import IdempotencyConflict, IdempotencyInProgress
from ..http.route_context import RouteContext
from ..http.schemas import (
    ReviewSplitInspection,
    SpeechOptimizationConfiguration,
    WorkflowInputSelection,
)
from ..jobs.workflow_inputs import (
    configure_speech_optimization,
    get_workflow_inputs,
    select_workflow_input,
)
from ..settings.settings_policy import RevisionConflict
from ..subtitles.evidence_catalogue import evidence_choices


def register_workflow_improvements_routes(app: DomainBlueprints, context: RouteContext) -> None:
    services = context.services
    require_scope = context.guards.require_scope
    error_response = context.guards.error_response

    @app.get("/api/v1/dispatch-runs/<run_id>/preview")
    @require_scope("app.read")
    def dispatch_preview(run_id: str):
        try:
            ordinal = request.args.get("batch_ordinal")
            result = get_dispatch_preview(
                services,
                run_id,
                batch_ordinal=int(ordinal) if ordinal is not None else None,
                offset=int(request.args.get("offset", "0")),
                limit=int(request.args.get("limit", "20")),
            )
        except KeyError:
            return error_response("not_found", "Dispatch run not found.", 404)
        except ValueError as error:
            return error_response("validation_error", str(error), 422)
        return jsonify(result)

    @app.get("/api/v1/sessions/<session_id>/workflow-inputs")
    @require_scope("app.read")
    def workflow_inputs_get(session_id: str):
        try:
            return jsonify(get_workflow_inputs(services, session_id))
        except KeyError:
            return error_response("not_found", "Project not found.", 404)

    @app.put("/api/v1/sessions/<session_id>/workflow-inputs")
    @require_scope("app.write")
    def workflow_input_select(session_id: str):
        payload = WorkflowInputSelection.model_validate(request.get_json(silent=True) or {})
        key = str(request.headers.get("Idempotency-Key") or "").strip()
        if not key:
            return error_response(
                "idempotency_key_required", "Input selection requires Idempotency-Key.", 400
            )
        principal = context.guards.principal()
        if principal is None:
            return error_response(
                "authentication_required", "Sign in to select a workflow input.", 401
            )
        values = {"session_id": session_id, **payload.model_dump(mode="json")}
        try:
            with services.database.immediate_session() as db_session:
                reservation = services.idempotency.begin(
                    db_session,
                    principal=principal,
                    operation_id="selectWorkflowInput",
                    idempotency_key=key,
                    payload=values,
                )
                if reservation.response is not None:
                    result, status = reservation.response
                    response = jsonify(result)
                    response.status_code = status
                    response.headers["Idempotency-Replayed"] = "true"
                    return response
                result = select_workflow_input(services, **values, db_session=db_session)
                services.idempotency.complete(
                    db_session,
                    reservation,
                    response=result,
                    status_code=200,
                    resource_kind="workflow_input",
                    resource_id=session_id,
                )
        except (IdempotencyConflict, IdempotencyInProgress) as error:
            return error_response(error.code, str(error), 409, {"retryable": error.retryable})
        except KeyError:
            return error_response("not_found", "Project or input artifact not found.", 404)
        except (RevisionConflict, RuntimeError) as error:
            return error_response("revision_conflict", str(error), 409)
        except ValueError as error:
            return error_response("validation_error", str(error), 422)
        return jsonify(result)

    @app.post("/api/v1/sessions/<session_id>/workflow-inputs/speech-optimization")
    @require_scope("app.write")
    def speech_optimization_configure(session_id: str):
        payload = SpeechOptimizationConfiguration.model_validate(
            request.get_json(silent=True) or {}
        )
        key = str(request.headers.get("Idempotency-Key") or "").strip()
        if not key:
            return error_response(
                "idempotency_key_required", "Speech configuration requires Idempotency-Key.", 400
            )
        principal = context.guards.principal()
        if principal is None:
            return error_response(
                "authentication_required", "Sign in to configure speech optimization.", 401
            )
        values = {"session_id": session_id, **payload.model_dump(mode="json")}
        try:
            with services.database.immediate_session() as db_session:
                reservation = services.idempotency.begin(
                    db_session,
                    principal=principal,
                    operation_id="configureSpeechOptimization",
                    idempotency_key=key,
                    payload=values,
                )
                if reservation.response is not None:
                    result, status = reservation.response
                    response = jsonify(result)
                    response.status_code = status
                    response.headers["Idempotency-Replayed"] = "true"
                    return response
                result = configure_speech_optimization(services, **values, db_session=db_session)
                services.idempotency.complete(
                    db_session,
                    reservation,
                    response=result,
                    status_code=200,
                    resource_kind="speech_optimization_configuration",
                    resource_id=session_id,
                )
        except (IdempotencyConflict, IdempotencyInProgress) as error:
            return error_response(error.code, str(error), 409, {"retryable": error.retryable})
        except KeyError:
            return error_response("not_found", "Project not found.", 404)
        except RevisionConflict as error:
            return error_response("revision_conflict", str(error), 409)
        except ValueError as error:
            return error_response("validation_error", str(error), 422)
        return jsonify(result)

    @app.get("/api/v1/subtitle-evidence/routes")
    @require_scope("app.read")
    def subtitle_evidence_routes():
        language = str(request.args.get("language") or "").strip() or None
        if language and len(language) > 40:
            return error_response(
                "validation_error", "Language must be at most 40 characters.", 422
            )
        session_id = request.args.get("session_id")
        if session_id is not None and not 1 <= len(session_id) <= 80:
            return error_response(
                "validation_error", "session_id must be between 1 and 80 characters.", 422
            )
        try:
            return jsonify(
                evidence_choices(
                    services.database,
                    services.paths,
                    context.guards.access_context(),
                    session_id=session_id,
                    language=language,
                    include_languages=request.args.get("include_languages") == "true",
                )
            )
        except KeyError:
            return error_response("not_found", "Project not found.", 404)

    @app.post("/api/v1/sessions/<session_id>/subtitles/split-boundaries")
    @require_scope("app.read")
    def subtitle_review_split_boundaries(session_id: str):
        payload = ReviewSplitInspection.model_validate(request.get_json(silent=True) or {})
        try:
            result = services.subtitle_review.inspect_review_split_boundaries(
                session_id,
                payload.source_artifact_id,
                payload.segment_id,
                payload.expected_revision,
                payload.offset,
                payload.limit,
            )
        except KeyError:
            return error_response("not_found", "Subtitle source or segment not found.", 404)
        except RuntimeError as error:
            return error_response("revision_conflict", str(error), 409)
        except ValueError as error:
            return error_response("validation_error", str(error), 422)
        return jsonify(result)
