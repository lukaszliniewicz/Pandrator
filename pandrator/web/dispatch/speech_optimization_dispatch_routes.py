"""HTTP routes for passive speech-text optimisation dispatch."""

from __future__ import annotations

from typing import Any

from flask import g, jsonify, request

from ..accounts.auth import Principal
from ..http.domain_blueprints import DomainBlueprints
from ..http.idempotency import IdempotencyConflict, IdempotencyInProgress
from ..http.route_context import RouteContext
from ..http.schemas import EditingDispatchRunTerminationRequest
from ..jobs.dispatch_termination import terminate_editing_dispatch_run_in_session
from ..settings.guest_run_choices import require_guest_run_choices
from .dispatch import DispatchError
from .dispatch_schemas import (
    DispatchBatchClaimRequest,
    DispatchBatchReleaseRequest,
    DispatchBatchRenewRequest,
    SpeechOptimizationDispatchBatchSubmitRequest,
    SpeechOptimizationDispatchRunCreateRequest,
)


def register_speech_optimization_dispatch_routes(
    app: DomainBlueprints,
    context: RouteContext,
) -> None:
    services = context.services
    database = services.database
    dispatch = services.speech_optimization_dispatch
    require_scope = context.guards.require_scope
    error_response = context.guards.error_response

    def dispatch_error(error: DispatchError):
        details: dict[str, Any] = {}
        if isinstance(error.details, dict):
            details.update(error.details)
        elif error.details is not None:
            details["details"] = error.details
        details["retryable"] = error.retryable
        return error_response(error.code, str(error), error.status, details)

    def error_body(error: DispatchError) -> dict[str, Any]:
        details: dict[str, Any] = {}
        if isinstance(error.details, dict):
            details.update(error.details)
        elif error.details is not None:
            details["details"] = error.details
        details["retryable"] = error.retryable
        return {
            "error": {
                "code": error.code,
                "message": str(error),
                "details": details,
                "request_id": getattr(g, "request_id", ""),
            }
        }

    def idempotency_error(error: Exception):
        if isinstance(error, (IdempotencyConflict, IdempotencyInProgress)):
            return error_response(
                error.code,
                str(error),
                409,
                {"retryable": error.retryable},
            )
        return error_response("idempotency_key_required", str(error), 400)

    def request_key(*, required: bool) -> tuple[str | None, Any | None]:
        raw = str(request.headers.get("Idempotency-Key") or "").strip()
        if not raw and required:
            return None, error_response(
                "idempotency_key_required",
                "This dispatch operation requires Idempotency-Key.",
                400,
            )
        if not raw:
            principal = context.guards.principal()
            if principal is not None and principal.kind in {
                "automation_client",
                "manager_bootstrap",
            }:
                return None, error_response(
                    "idempotency_key_required",
                    "This automation write requires Idempotency-Key.",
                    400,
                )
            return None, None
        return raw, None

    def authenticated_principal() -> Principal:
        principal = context.guards.principal()
        if principal is None:
            raise RuntimeError("An authenticated principal is required.")
        return principal

    def replay_response(reservation):
        replay = reservation.response
        if replay is None:
            return None
        payload, status = replay
        response = jsonify(payload)
        response.status_code = status
        response.headers["Idempotency-Replayed"] = "true"
        return response

    @app.post("/api/v1/sessions/<session_id>/speech-optimization-dispatch-runs")
    @require_scope("app.run")
    def create_speech_optimization_dispatch_run(session_id: str):
        payload = SpeechOptimizationDispatchRunCreateRequest.model_validate(
            request.get_json(silent=True) or {}
        )
        key, key_error = request_key(required=False)
        if key_error is not None:
            return key_error
        body = payload.model_dump(mode="json")
        try:
            with database.immediate_session() as db_session:
                reservation = None
                if key is not None:
                    try:
                        reservation = services.idempotency.begin(
                            db_session,
                            principal=authenticated_principal(),
                            operation_id="createSpeechOptimizationDispatchRun",
                            idempotency_key=key,
                            payload={"session_id": session_id, **body},
                        )
                    except (
                        IdempotencyConflict,
                        IdempotencyInProgress,
                        ValueError,
                    ) as error:
                        return idempotency_error(error)
                    replay = replay_response(reservation)
                    if replay is not None:
                        return replay
                if payload.tts_service:
                    # Only a new request is held to the project's present choice.
                    require_guest_run_choices(
                        database, session_id, {"tts": {"service": payload.tts_service}}
                    )
                result = dispatch.create_in_session(
                    db_session,
                    session_id=session_id,
                    **body,
                )
                if reservation is not None:
                    services.idempotency.complete(
                        db_session,
                        reservation,
                        response=result,
                        status_code=201,
                        resource_kind="speech_optimization_dispatch_run",
                        resource_id=result["id"],
                    )
            return jsonify(result), 201
        except DispatchError as error:
            return dispatch_error(error)

    @app.get("/api/v1/sessions/<session_id>/speech-optimization-dispatch-runs")
    @require_scope("app.read")
    def list_speech_optimization_dispatch_runs(session_id: str):
        limit = request.args.get("limit", 50, type=int) or 50
        return jsonify({"items": dispatch.list_runs(session_id, limit=limit)})

    @app.get("/api/v1/speech-optimization-dispatch-runs/<run_id>")
    @require_scope("app.read")
    def get_speech_optimization_dispatch_run(run_id: str):
        try:
            return jsonify(dispatch.get(run_id))
        except DispatchError as error:
            return dispatch_error(error)

    @app.post("/api/v1/speech-optimization-dispatch-runs/<run_id>/terminate")
    @require_scope("app.run")
    def terminate_speech_optimization_dispatch_run(run_id: str):
        principal = context.guards.principal()
        if principal is None:
            return error_response(
                "authentication_required", "Sign in to terminate a dispatch run.", 401
            )
        payload = EditingDispatchRunTerminationRequest.model_validate(
            request.get_json(silent=True) or {}
        )
        body = payload.model_dump(mode="json")
        key, key_error = request_key(required=True)
        if key_error is not None:
            return key_error
        assert key is not None
        try:
            with database.immediate_session() as db_session:
                try:
                    reservation = services.idempotency.begin(
                        db_session,
                        principal=principal,
                        operation_id="terminateSpeechOptimizationDispatchRun",
                        idempotency_key=key,
                        payload={"run_id": run_id, **body},
                    )
                except (
                    IdempotencyConflict,
                    IdempotencyInProgress,
                    ValueError,
                ) as error:
                    return idempotency_error(error)
                replay = replay_response(reservation)
                if replay is not None:
                    return replay
                result = terminate_editing_dispatch_run_in_session(
                    db_session,
                    kind="speech_optimization",
                    run_id=run_id,
                    expected_status=payload.expected_status,
                    action=payload.action,
                    reason=payload.reason,
                    replacement_run_id=payload.replacement_run_id,
                    payload_for_run=dispatch._run_payload,
                )
                services.idempotency.complete(
                    db_session,
                    reservation,
                    response=result,
                    status_code=200,
                    resource_kind="speech_optimization_dispatch_run",
                    resource_id=run_id,
                )
            return jsonify(result)
        except DispatchError as error:
            return dispatch_error(error)

    @app.post("/api/v1/speech-optimization-dispatch-runs/<run_id>/claim")
    @require_scope("app.run")
    def claim_speech_optimization_dispatch_batch(run_id: str):
        payload = DispatchBatchClaimRequest.model_validate(request.get_json(silent=True) or {})
        key, key_error = request_key(required=True)
        if key_error is not None:
            return key_error
        assert key is not None
        try:
            with database.immediate_session() as db_session:
                try:
                    services.idempotency.validate_key(key)
                except ValueError as error:
                    return idempotency_error(error)
                try:
                    result = dispatch.claim_in_session(
                        db_session,
                        run_id=run_id,
                        claim_key=key,
                        **payload.model_dump(),
                    )
                except DispatchError as error:
                    # Inside the transaction: a run that ended here stays ended.
                    return dispatch_error(error)
            return jsonify(result)
        except DispatchError as error:
            return dispatch_error(error)

    @app.post("/api/v1/speech-optimization-dispatch-batches/<batch_id>/renew")
    @require_scope("app.run")
    def renew_speech_optimization_dispatch_batch(batch_id: str):
        payload = DispatchBatchRenewRequest.model_validate(request.get_json(silent=True) or {})
        key, key_error = request_key(required=False)
        if key_error is not None:
            return key_error
        body = payload.model_dump(mode="json")
        try:
            with database.immediate_session() as db_session:
                reservation = None
                if key is not None:
                    try:
                        reservation = services.idempotency.begin(
                            db_session,
                            principal=authenticated_principal(),
                            operation_id="renewSpeechOptimizationDispatchBatch",
                            idempotency_key=key,
                            payload={"batch_id": batch_id, **body},
                        )
                    except (
                        IdempotencyConflict,
                        IdempotencyInProgress,
                        ValueError,
                    ) as error:
                        return idempotency_error(error)
                    replay = replay_response(reservation)
                    if replay is not None:
                        return replay
                result = dispatch.renew_in_session(db_session, batch_id=batch_id, **body)
                if reservation is not None:
                    services.idempotency.complete(
                        db_session,
                        reservation,
                        response=result,
                        status_code=200,
                        resource_kind="speech_optimization_dispatch_batch",
                        resource_id=batch_id,
                    )
            return jsonify(result)
        except DispatchError as error:
            return dispatch_error(error)

    @app.post("/api/v1/speech-optimization-dispatch-batches/<batch_id>/release")
    @require_scope("app.run")
    def release_speech_optimization_dispatch_batch(batch_id: str):
        payload = DispatchBatchReleaseRequest.model_validate(request.get_json(silent=True) or {})
        key, key_error = request_key(required=False)
        if key_error is not None:
            return key_error
        body = payload.model_dump(mode="json")
        try:
            with database.immediate_session() as db_session:
                reservation = None
                if key is not None:
                    try:
                        reservation = services.idempotency.begin(
                            db_session,
                            principal=authenticated_principal(),
                            operation_id="releaseSpeechOptimizationDispatchBatch",
                            idempotency_key=key,
                            payload={"batch_id": batch_id, **body},
                        )
                    except (
                        IdempotencyConflict,
                        IdempotencyInProgress,
                        ValueError,
                    ) as error:
                        return idempotency_error(error)
                    replay = replay_response(reservation)
                    if replay is not None:
                        return replay
                result = dispatch.release_in_session(db_session, batch_id=batch_id, **body)
                if reservation is not None:
                    services.idempotency.complete(
                        db_session,
                        reservation,
                        response=result,
                        status_code=200,
                        resource_kind="speech_optimization_dispatch_batch",
                        resource_id=batch_id,
                    )
            return jsonify(result)
        except DispatchError as error:
            return dispatch_error(error)

    @app.post("/api/v1/speech-optimization-dispatch-batches/<batch_id>/submit")
    @require_scope("app.run")
    def submit_speech_optimization_dispatch_batch(batch_id: str):
        payload = SpeechOptimizationDispatchBatchSubmitRequest.model_validate(
            request.get_json(silent=True) or {}
        )
        key, key_error = request_key(required=True)
        if key_error is not None:
            return key_error
        assert key is not None
        try:
            with database.immediate_session() as db_session:
                try:
                    services.idempotency.validate_key(key)
                except ValueError as error:
                    return idempotency_error(error)
                try:
                    result, status = dispatch.submit_in_session(
                        db_session,
                        batch_id=batch_id,
                        submission_key=key,
                        **payload.model_dump(mode="json"),
                    )
                except DispatchError as error:
                    # Finalization conflicts can accept the batch and mark the run
                    # failed. Return inside the transaction so those terminal
                    # state changes commit instead of being rolled back.
                    if error.status == 422:
                        return jsonify(error_body(error)), error.status
                    return dispatch_error(error)
            return jsonify(result), status
        except DispatchError as error:
            if error.status == 422:
                return jsonify(error_body(error)), error.status
            return dispatch_error(error)
