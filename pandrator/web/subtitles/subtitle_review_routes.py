"""Reviewing subtitles, and the evidence for doubtful words."""

from __future__ import annotations

from flask import g, jsonify, request

from ..access.contracts import ProjectAction
from ..accounts.execution_actor import execution_actor_scope
from ..accounts.installation_mode import installation_mode_in_session
from ..db.models import SubtitleEvidence
from ..http.domain_blueprints import DomainBlueprints
from ..http.http_idempotency import MutationIdempotency
from ..http.idempotency import IdempotencyConflict, IdempotencyInProgress
from ..http.route_context import RouteContext
from ..http.schemas import (
    SubtitleEvidenceCreateRequest,
    SubtitleEvidenceResolveRequest,
    SubtitleLayoutRequest,
    SubtitlePassageReviewRequest,
    SubtitleReviewRequest,
    SubtitleRowsRequest,
)
from ..settings.guest_choices import require_guest_recognition
from .evidence_access import (
    EvidenceRevisionConflict,
    EvidenceRevisionRequired,
    authorize_evidence_request,
    evidence_revision,
    get_evidence_in_session,
    list_evidence_in_session,
    require_evidence_access,
    require_evidence_revision,
)


def register_subtitle_review_routes(app: DomainBlueprints, context: RouteContext) -> None:
    services = context.services
    database = services.database
    sessions = services.sessions
    subtitle_review = services.subtitle_review
    subtitle_evidence = services.subtitle_evidence
    error_response = context.guards.error_response
    require_scope = context.guards.require_scope
    idempotency = MutationIdempotency(context)
    mutation_idempotency_key = idempotency.require_key
    idempotency_failure = idempotency.failure

    @app.get("/api/v1/sessions/<session_id>/subtitles")
    @require_scope("app.read")
    def subtitle_documents(session_id: str):
        rows = request.args.get("rows", "true").strip().lower()
        if rows not in {"true", "false"}:
            return error_response("validation_error", "rows must be true or false.", 422)
        try:
            sessions.get(session_id)
            return jsonify(
                subtitle_review.documents(
                    session_id,
                    stage=request.args.get("stage"),
                    rows=rows == "true",
                )
            )
        except KeyError:
            return error_response("not_found", "Project or subtitle document not found.", 404)
        except ValueError as error:
            return error_response("validation_error", str(error), 422)

    @app.get("/api/v1/sessions/<session_id>/subtitles/catalog")
    @require_scope("app.read")
    def subtitle_catalog(session_id: str):
        try:
            sessions.get(session_id)
            return jsonify(subtitle_review.catalog(session_id))
        except KeyError:
            return error_response("not_found", "Project not found.", 404)

    @app.get("/api/v1/sessions/<session_id>/subtitles/review")
    @require_scope("app.read")
    def subtitle_review_exact(session_id: str):
        try:
            sessions.get(session_id)
            artifact_ids = request.args.getlist("artifact_id")
            return jsonify(subtitle_review.review(session_id, artifact_ids))
        except KeyError:
            return error_response("not_found", "Subtitle artifact not found in this project.", 404)
        except ValueError as error:
            return error_response("validation_error", str(error), 422)

    def save_subtitle_mutation(
        session_id: str,
        stage: str,
        request_model: type[
            SubtitleReviewRequest
            | SubtitlePassageReviewRequest
            | SubtitleRowsRequest
            | SubtitleLayoutRequest
        ],
    ):
        payload = request_model.model_validate(request.get_json(silent=True) or {})
        idempotency_key, idempotency_error = mutation_idempotency_key()
        if idempotency_error is not None:
            return idempotency_error
        try:
            mutations = services.subtitle_mutations
            principal = idempotency.principal()
            if isinstance(payload, SubtitlePassageReviewRequest):
                result = mutations.save_passage_review(
                    session_id,
                    stage,
                    payload,
                    principal=principal,
                    idempotency_key=idempotency_key,
                )
            elif isinstance(payload, SubtitleRowsRequest):
                result = mutations.save_rows(
                    session_id,
                    stage,
                    payload,
                    principal=principal,
                    idempotency_key=idempotency_key,
                )
            elif isinstance(payload, SubtitleLayoutRequest):
                result = mutations.lay_out_again(
                    session_id,
                    stage,
                    payload,
                    principal=principal,
                    idempotency_key=idempotency_key,
                )
            else:
                result = mutations.save_review(
                    session_id,
                    stage,
                    payload,
                    principal=principal,
                    idempotency_key=idempotency_key,
                )
        except (IdempotencyConflict, IdempotencyInProgress) as error:
            return idempotency_failure(error)
        except KeyError:
            return error_response("not_found", "Subtitle document not found.", 404)
        except RuntimeError as error:
            return error_response("revision_conflict", str(error), 409)
        except ValueError as error:
            return error_response("validation_error", str(error), 422)
        response = jsonify(result.payload)
        response.status_code = result.status_code
        if result.replayed:
            response.headers["Idempotency-Replayed"] = "true"
        return response

    @app.post("/api/v1/sessions/<session_id>/subtitles/<stage>/review")
    @require_scope("app.write")
    def subtitle_save_review(session_id: str, stage: str):
        return save_subtitle_mutation(session_id, stage, SubtitleReviewRequest)

    @app.post("/api/v1/sessions/<session_id>/subtitles/<stage>/passage-review")
    @require_scope("app.write")
    def subtitle_save_passage_review(session_id: str, stage: str):
        return save_subtitle_mutation(session_id, stage, SubtitlePassageReviewRequest)

    @app.post("/api/v1/sessions/<session_id>/subtitles/<stage>/rows")
    @require_scope("app.write")
    def subtitle_save_rows(session_id: str, stage: str):
        return save_subtitle_mutation(session_id, stage, SubtitleRowsRequest)

    @app.post("/api/v1/sessions/<session_id>/subtitles/<stage>/layout")
    @require_scope("app.write")
    def subtitle_lay_out_again(session_id: str, stage: str):
        return save_subtitle_mutation(session_id, stage, SubtitleLayoutRequest)

    @app.post("/api/v1/sessions/<session_id>/subtitle-evidence")
    @context.guards.require_scope("app.run")
    def subtitle_evidence_create(session_id: str):
        request.max_content_length = 32 * 1024
        payload = SubtitleEvidenceCreateRequest.model_validate(request.get_json(silent=True) or {})
        values = payload.model_dump(mode="json")
        if not values.get("force_refresh"):
            values.pop("force_refresh", None)
        idempotency_key, idempotency_error = mutation_idempotency_key()
        if idempotency_error is not None:
            return idempotency_error
        reservation = None
        try:
            with database.immediate_session() as db_session:
                access = context.guards.access_context()
                authorize_evidence_request(db_session, access, session_id, values)
                if idempotency_key is not None:
                    reservation = services.idempotency.begin(
                        db_session,
                        principal=idempotency.principal(),
                        operation_id="requestSubtitleEvidence",
                        idempotency_key=idempotency_key,
                        payload={"session_id": session_id, **values},
                    )
                    if reservation.response is not None:
                        if (
                            reservation.record.resource_kind != "subtitle_evidence"
                            or not reservation.record.resource_id
                        ):
                            raise KeyError("Subtitle evidence not found.")
                        require_evidence_access(
                            db_session,
                            access,
                            reservation.record.resource_id,
                            ProjectAction.RUN,
                            expected_session_id=session_id,
                        )
                        result, status_code = reservation.response
                        response = jsonify(result)
                        response.status_code = status_code
                        response.headers["Idempotency-Replayed"] = "true"
                        return response
                # Only a new request is held to the project's present engine.
                require_guest_recognition(database, db_session, session_id, values)
                with execution_actor_scope(access.actor):
                    result = subtitle_evidence.request_in_session(db_session, session_id, values)
                record = db_session.get(SubtitleEvidence, str(result["record"]["id"]))
                assert record is not None and record.session_id == session_id
                result["record"]["revision"] = evidence_revision(record)
                if reservation is not None:
                    services.idempotency.complete(
                        db_session,
                        reservation,
                        response=result,
                        status_code=202,
                        resource_kind="subtitle_evidence",
                        resource_id=str(result["record"]["id"]),
                    )
        except KeyError:
            return error_response("not_found", "Project or subtitle artifact not found.", 404)
        except (IdempotencyConflict, IdempotencyInProgress) as error:
            return idempotency_failure(error)
        except ValueError as error:
            return error_response("validation_error", str(error), 422)
        g.audit_resource_kind = "subtitle_evidence"
        g.audit_resource_id = str(result["record"]["id"])
        return jsonify(result), 202

    @app.get("/api/v1/sessions/<session_id>/subtitle-evidence")
    @require_scope("app.read")
    def subtitle_evidence_list(session_id: str):
        include_referenced = request.args.get("include_referenced", "false")
        source_artifact_id = request.args.get("source_artifact_id") or None
        if include_referenced not in {"true", "false"}:
            return error_response(
                "validation_error", "include_referenced must be true or false.", 422
            )
        if include_referenced == "true" and not source_artifact_id:
            return error_response(
                "validation_error", "Choose a subtitle artifact to include its saved evidence.", 422
            )
        try:
            with database.snapshot_session() as db_session:
                return jsonify(
                    list_evidence_in_session(
                        db_session,
                        context.guards.access_context(),
                        session_id,
                        source_artifact_id,
                        include_referenced=include_referenced == "true",
                    )
                )
        except KeyError:
            return error_response("not_found", "Project not found.", 404)
        except ValueError as error:
            return error_response("validation_error", str(error), 422)

    @app.get("/api/v1/subtitle-evidence/<evidence_id>")
    @require_scope("app.read")
    def subtitle_evidence_get(evidence_id: str):
        try:
            with database.snapshot_session() as db_session:
                return jsonify(
                    get_evidence_in_session(
                        db_session, context.guards.access_context(), evidence_id
                    )
                )
        except KeyError:
            return error_response("not_found", "Subtitle evidence not found.", 404)

    @app.post("/api/v1/sessions/<session_id>/subtitle-evidence/<evidence_id>/resolve")
    @context.guards.require_scope("app.write")
    def subtitle_evidence_resolve(session_id: str, evidence_id: str):
        request.max_content_length = 128 * 1024
        payload = SubtitleEvidenceResolveRequest.model_validate(request.get_json(silent=True) or {})
        values = payload.model_dump(mode="json")
        if values.get("expected_revision") is None:
            values.pop("expected_revision", None)
        idempotency_key, idempotency_error = mutation_idempotency_key()
        if idempotency_error is not None:
            return idempotency_error
        reservation = None
        try:
            with database.immediate_session() as db_session:
                access = context.guards.access_context()
                record, _root = require_evidence_access(
                    db_session,
                    access,
                    evidence_id,
                    ProjectAction.REVIEW,
                    expected_session_id=session_id,
                )
                if idempotency_key is not None:
                    principal = context.guards.principal()
                    assert principal is not None
                    reservation = services.idempotency.begin(
                        db_session,
                        principal=principal,
                        operation_id="resolveSubtitleEvidence",
                        idempotency_key=idempotency_key,
                        payload={
                            "session_id": session_id,
                            "evidence_id": evidence_id,
                            **values,
                        },
                    )
                    if reservation.response is not None:
                        if (
                            reservation.record.resource_kind != "subtitle_evidence"
                            or reservation.record.resource_id != evidence_id
                        ):
                            raise KeyError("Subtitle evidence not found.")
                        result, status_code = reservation.response
                        response = jsonify(result)
                        response.status_code = status_code
                        response.headers["Idempotency-Replayed"] = "true"
                        return response
                require_evidence_revision(
                    record,
                    payload.expected_revision,
                    required=installation_mode_in_session(db_session).enabled,
                )
                result = subtitle_evidence.resolve_in_session(
                    db_session, session_id, evidence_id, values
                )
                result["record"]["revision"] = evidence_revision(record)
                services.audit.record_command_in_session(
                    db_session,
                    access,
                    action="subtitle_evidence.resolve",
                    workspace_id=evidence_id,
                    resource_kind="subtitle_evidence",
                    metadata={},
                )
                if reservation is not None:
                    services.idempotency.complete(
                        db_session,
                        reservation,
                        response=result,
                        status_code=200,
                        resource_kind="subtitle_evidence",
                        resource_id=evidence_id,
                    )
        except KeyError:
            return error_response("not_found", "Subtitle evidence not found.", 404)
        except (IdempotencyConflict, IdempotencyInProgress) as error:
            return idempotency_failure(error)
        except EvidenceRevisionRequired as error:
            return error_response("precondition_required", str(error), 428)
        except EvidenceRevisionConflict as error:
            return error_response("evidence_revision_conflict", str(error), 409)
        except ValueError as error:
            return error_response("evidence_conflict", str(error), 409)
        g.audit_resource_kind = "subtitle_evidence"
        g.audit_resource_id = evidence_id
        return jsonify(result)
