"""Read the left-out list and put passages back into the cleaned text."""

from __future__ import annotations

from flask import jsonify, request

from ..access.contracts import AccessDenied, ProjectAction
from ..access.current_session_policy import require_current_session_access
from ..access.session_policy import SessionNotFound
from ..http.domain_blueprints import DomainBlueprints
from ..http.http_idempotency import MutationIdempotency
from ..http.idempotency import IdempotencyConflict, IdempotencyInProgress
from ..http.request_errors import error_message
from ..http.route_context import RouteContext
from ..http.schemas import LeftOutPutBackRequest
from ..settings.settings_policy import RevisionConflict
from .source_left_out import (
    LeftOutError,
    LeftOutNotFound,
    LeftOutRevisionConflict,
    list_left_out,
    put_back_left_out,
)


def register_source_left_out_routes(app: DomainBlueprints, context: RouteContext) -> None:
    services = context.services
    database = services.database
    require_scope = context.guards.require_scope
    error_response = context.guards.error_response
    idempotency = MutationIdempotency(context)

    def idempotency_error(error: Exception):
        if isinstance(error, (IdempotencyConflict, IdempotencyInProgress)):
            return error_response(
                error.code,
                str(error),
                409,
                {"retryable": error.retryable},
            )
        return error_response("idempotency_key_required", str(error), 400)

    @app.get("/api/v1/sessions/<session_id>/sources/<artifact_id>/left-out")
    @require_scope("app.read")
    def source_left_out_list(session_id: str, artifact_id: str):
        try:
            offset = int(request.args.get("offset", 0))
            limit = int(request.args.get("limit", 100))
            reason = request.args.get("reason") or None
        except ValueError:
            return error_response("validation_error", "offset and limit must be numbers.", 422)
        try:
            with database.session() as session:
                require_current_session_access(session, session_id, ProjectAction.READ)
                return jsonify(
                    list_left_out(
                        session,
                        session_id,
                        artifact_id,
                        paths=services.artifacts.paths,
                        offset=offset,
                        limit=limit,
                        reason=reason,
                    )
                )
        except (AccessDenied, LeftOutNotFound, SessionNotFound, KeyError):
            return error_response(
                "not_found", "The cleaned text or left-out list was not found.", 404
            )
        except LeftOutError as error:
            return error_response(error.code, str(error), error.status)

    @app.post("/api/v1/sessions/<session_id>/sources/<artifact_id>/left-out/restore")
    @require_scope("app.run")
    def source_left_out_restore(session_id: str, artifact_id: str):
        try:
            payload = LeftOutPutBackRequest.model_validate(request.get_json(silent=True) or {})
        except ValueError as error:
            return error_response("validation_error", error_message(error), 422)
        raw_key = str(request.headers.get("Idempotency-Key") or "").strip()
        body = payload.model_dump(mode="json")
        try:
            with database.immediate_session() as session:
                require_current_session_access(session, session_id, ProjectAction.RUN)
                from .source_management import assert_session_idle

                assert_session_idle(session, session_id)
                reservation = None
                if raw_key:
                    reservation = services.idempotency.begin(
                        session,
                        principal=idempotency.principal(),
                        operation_id="putBackLeftOut",
                        idempotency_key=raw_key,
                        payload={
                            "session_id": session_id,
                            "artifact_id": artifact_id,
                            **body,
                        },
                    )
                    if reservation.response is not None:
                        replay_payload, replay_status = reservation.response
                        response = jsonify(replay_payload)
                        response.status_code = replay_status
                        response.headers["Idempotency-Replayed"] = "true"
                        return response
                result = put_back_left_out(
                    session,
                    session_id,
                    artifact_id,
                    artifacts=services.artifacts,
                    entry_ids=body.get("entry_ids"),
                    reason=body.get("reason"),
                    expected_clean_text_artifact_id=body.get("expected_clean_text_artifact_id"),
                    expected_content_hash=body.get("expected_content_hash"),
                    take_back=bool(body.get("take_back")),
                )
                if reservation is not None:
                    services.idempotency.complete(
                        session,
                        reservation,
                        response=result,
                        status_code=200,
                        resource_kind="left_out_restore",
                        resource_id=result.get("artifact_id") or artifact_id,
                    )
            return jsonify(result)
        except (AccessDenied, LeftOutNotFound, SessionNotFound, KeyError):
            return error_response(
                "not_found", "The cleaned text or left-out list was not found.", 404
            )
        except (RevisionConflict, LeftOutRevisionConflict) as error:
            return error_response("revision_conflict", str(error), 409)
        except LeftOutError as error:
            return error_response(error.code, str(error), error.status)
        except (IdempotencyConflict, IdempotencyInProgress) as error:
            return idempotency_error(error)
