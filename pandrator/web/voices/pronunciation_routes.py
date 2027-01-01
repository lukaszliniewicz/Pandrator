"""The dictionary of reviewed pronunciations."""

from __future__ import annotations

from functools import wraps

from flask import jsonify, request

from ..access.contracts import ProjectNotFound, WorkspaceNotFound
from ..access.session_policy import SessionNotFound
from ..access.workspace_policy import WorkspaceAction
from ..http.domain_blueprints import DomainBlueprints
from ..http.route_context import RouteContext
from ..http.schemas import PronunciationCreate, PronunciationUpdate
from ..ownership.pronunciation_identity import (
    PronunciationScopeInvalid,
    require_pronunciation_workspace,
)
from .pronunciations import PronunciationCursorInvalid


def register_pronunciation_routes(app: DomainBlueprints, context: RouteContext) -> None:
    services = context.services
    database = services.database
    pronunciations = services.pronunciations
    error_response = context.guards.error_response
    require_scope = context.guards.require_scope

    def pronunciation_errors(function):
        @wraps(function)
        def wrapped(*args, **kwargs):
            try:
                return function(*args, **kwargs)
            except (PronunciationScopeInvalid, PronunciationCursorInvalid) as error:
                return error_response("validation_error", str(error), 422)
            except (WorkspaceNotFound, ProjectNotFound, SessionNotFound):
                return error_response("not_found", "Pronunciation workspace not found.", 404)

        return wrapped

    @app.get("/api/v1/pronunciations")
    @require_scope("app.read")
    @pronunciation_errors
    def pronunciation_list():
        with database.snapshot_session() as db_session:
            access = require_pronunciation_workspace(
                db_session,
                context.guards.access_context(),
                request.args.get("workspace_id"),
                session_id=request.args.get("session_id"),
            )
        page = pronunciations.page(
            query=str(request.args.get("q") or ""),
            language=str(request.args.get("language") or ""),
            status=str(request.args.get("status") or ""),
            scope=str(request.args.get("scope") or ""),
            session_id=str(request.args.get("session_id") or ""),
            limit=request.args.get("limit", 500, type=int),
            cursor=request.args.get("cursor") or None,
            workspace_id=access.id,
        )
        return jsonify(
            {
                **page,
                "workspace_id": access.id,
                "can_edit": WorkspaceAction.EDIT in access.allowed_actions,
            }
        )

    @app.post("/api/v1/pronunciations")
    @require_scope("app.write")
    @pronunciation_errors
    def pronunciation_create():
        payload = PronunciationCreate.model_validate(request.get_json(silent=True) or {})
        values = payload.model_dump()
        requested_workspace = values.pop("workspace_id")
        session_id = values.get("session_id") if values.get("scope") == "session" else None
        with database.snapshot_session() as db_session:
            access = require_pronunciation_workspace(
                db_session,
                context.guards.access_context(),
                requested_workspace,
                session_id=session_id,
                write=True,
            )
        try:
            created = pronunciations.create(values, workspace_id=access.id)
        except KeyError:
            return error_response("not_found", "Project not found.", 404)
        except ValueError as error:
            return error_response("validation_error", str(error), 422)
        response = jsonify(created)
        response.headers["ETag"] = f'"{created["revision"]}"'
        return response, 201

    @app.patch("/api/v1/pronunciations/<entry_id>")
    @require_scope("app.write")
    @pronunciation_errors
    def pronunciation_update(entry_id: str):
        raw_etag = request.headers.get("If-Match", "").strip('W/" ')
        try:
            expected_revision = int(raw_etag)
        except ValueError:
            return error_response(
                "precondition_required",
                "If-Match must contain the current pronunciation revision.",
                428,
            )
        payload = PronunciationUpdate.model_validate(request.get_json(silent=True) or {})
        changes = payload.model_dump(exclude_unset=True)
        requested_workspace = changes.pop("workspace_id", None)
        session_id = changes.get("session_id") if changes.get("scope") == "session" else None
        with database.snapshot_session() as db_session:
            access = require_pronunciation_workspace(
                db_session,
                context.guards.access_context(),
                requested_workspace,
                session_id=session_id,
                write=True,
            )
        try:
            updated = pronunciations.update(
                entry_id,
                expected_revision,
                changes,
                workspace_id=access.id,
            )
        except KeyError:
            return error_response("not_found", "Pronunciation not found.", 404)
        except ValueError as error:
            code = "revision_conflict" if "another client" in str(error) else "validation_error"
            status = 409 if code == "revision_conflict" else 422
            return error_response(code, str(error), status)
        response = jsonify(updated)
        response.headers["ETag"] = f'"{updated["revision"]}"'
        return response

    @app.delete("/api/v1/pronunciations/<entry_id>")
    @require_scope("app.write")
    @pronunciation_errors
    def pronunciation_delete(entry_id: str):
        raw_etag = request.headers.get("If-Match", "").strip('W/" ')
        try:
            expected_revision = int(raw_etag)
        except ValueError:
            return error_response(
                "precondition_required",
                "If-Match must contain the current pronunciation revision.",
                428,
            )
        with database.snapshot_session() as db_session:
            access = require_pronunciation_workspace(
                db_session,
                context.guards.access_context(),
                request.args.get("workspace_id"),
                write=True,
            )
        try:
            pronunciations.delete(entry_id, expected_revision, workspace_id=access.id)
        except KeyError:
            return error_response("not_found", "Pronunciation not found.", 404)
        except ValueError as error:
            return error_response("revision_conflict", str(error), 409)
        return "", 204
