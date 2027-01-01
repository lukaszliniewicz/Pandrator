"""HTTP registration for session deletion and trash policy."""

from __future__ import annotations

from flask import jsonify, request
from sqlalchemy import select

from ..access.contracts import ProjectAction
from ..access.purge_policy import require_purge_policy_administration
from ..db.models import SessionRecord
from ..http.domain_blueprints import DomainBlueprints
from ..http.http_session_access import require_session_action
from ..http.route_context import RouteContext
from ..projects.models import Project
from ..settings.settings_policy import RevisionConflict as SourceChanged
from .session_purge import PurgeBlocked, SessionPurgeService
from .sessions import RevisionConflict
from .source_deletion import SourceDeletion, SourceInUse


def _delete_sources(sources: SourceDeletion, chosen: list[str]) -> list[dict[str, str]]:
    """Delete them after their project. Returns those that stay, with the reason."""
    kept = []
    for source_id in dict.fromkeys(chosen):
        try:
            sources.delete(source_id, trashed=False)
        except KeyError:
            continue
        except (ValueError, OSError) as error:
            kept.append({"id": source_id, "reason": str(error)})
    return kept


def register_session_purge_routes(app: DomainBlueprints, context: RouteContext) -> None:
    service = SessionPurgeService(context.services.database, context.services.paths)
    sources = SourceDeletion(context.services.artifacts)
    error_response = context.guards.error_response
    require_scope = context.guards.require_scope

    @app.get("/api/v1/sessions/<session_id>/purge-preview")
    @require_scope("app.read")
    def session_purge_preview(session_id: str):
        try:
            preview = service.preview(session_id)
            return jsonify({**preview, "own_sources": sources.used_only_by(session_id)})
        except KeyError:
            return error_response("not_found", "Project not found.", 404)
        except ValueError as error:
            return error_response("unsafe_storage", str(error), 409)

    @app.post("/api/v1/sessions/<session_id>/purge")
    @require_scope("app.write")
    @require_session_action(context, ProjectAction.PURGE)
    def session_purge(session_id: str):
        body = request.get_json(silent=True)
        required = {"expected_revision", "impact_token"}
        if not isinstance(body, dict) or set(body) - {"delete_sources"} != required:
            return error_response(
                "invalid_request", "expected_revision and impact_token are required.", 400
            )
        revision = body.get("expected_revision")
        token = body.get("impact_token")
        if (
            isinstance(revision, bool)
            or not isinstance(revision, int)
            or not isinstance(token, str)
            or len(token) != 64
        ):
            return error_response(
                "invalid_request", "expected_revision and impact_token are required.", 400
            )
        chosen = body.get("delete_sources", [])
        if not isinstance(chosen, list) or not all(isinstance(item, str) for item in chosen):
            return error_response("invalid_request", "delete_sources must be a list of ids.", 400)
        if set(chosen) - {source["id"] for source in sources.used_only_by(session_id)}:
            return error_response(
                "revision_conflict",
                "Another project uses one of these sources now; refresh the preview.",
                409,
            )
        with context.services.database.snapshot_session() as db_session:
            workspace_id = db_session.scalar(
                select(Project.workspace_id)
                .join(SessionRecord, SessionRecord.project_id == Project.id)
                .where(SessionRecord.id == session_id)
            )
        try:
            result = service.purge(session_id, revision, token)
        except KeyError:
            return error_response("not_found", "Project not found.", 404)
        except RevisionConflict as error:
            return error_response("revision_conflict", str(error), 409)
        except PurgeBlocked as error:
            return error_response("session_busy", str(error), 409, {"blockers": error.blockers})
        except ValueError as error:
            return error_response("unsafe_storage", str(error), 409)
        # Nobody may read a project that is gone, so its workspace hears of it without one.
        context.services.changes.note_workspace(workspace_id)
        if result["state"] == "complete" and chosen:
            result = {**result, "kept_sources": _delete_sources(sources, chosen)}
        return jsonify(result)

    @app.post("/api/v1/sources/<source_asset_id>/purge")
    @require_scope("app.write")
    def source_purge(source_asset_id: str):
        try:
            expected = int(request.headers.get("If-Match", "").strip('W/" '))
        except ValueError:
            return error_response(
                "precondition_required",
                "If-Match must contain the current source revision.",
                428,
            )
        try:
            return jsonify(sources.delete(source_asset_id, expected))
        except KeyError:
            return error_response("not_found", "Source asset not found.", 404)
        except SourceChanged as error:
            return error_response("revision_conflict", str(error), 409)
        except SourceInUse as error:
            return error_response("source_in_use", str(error), 409)
        except (OSError, ValueError) as error:
            return error_response("unsafe_storage", f"The file cannot be removed: {error}", 409)

    @app.get("/api/v1/session-trash-policy")
    @require_scope("app.read")
    def session_trash_policy_get():
        return jsonify(service.policy())

    @app.patch("/api/v1/session-trash-policy")
    @require_scope("app.admin")
    def session_trash_policy_patch():
        with context.services.database.snapshot_session() as session:
            require_purge_policy_administration(session)
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {"expected_revision", "days"}:
            return error_response(
                "invalid_request", "expected_revision and days are required.", 400
            )
        revision = body["expected_revision"]
        if isinstance(revision, bool) or not isinstance(revision, int):
            return error_response("invalid_request", "expected_revision must be an integer.", 400)
        try:
            return jsonify(service.update_policy(revision, body["days"]))
        except RevisionConflict as error:
            return error_response("revision_conflict", str(error), 409)
        except ValueError as error:
            return error_response("invalid_request", str(error), 400)
