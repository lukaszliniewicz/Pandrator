"""How much of the disk each project takes, and clearing what can be made again."""

from __future__ import annotations

from typing import Literal

from flask import jsonify, request

from ..access.contracts import ProjectAction
from ..http.domain_blueprints import DomainBlueprints
from ..http.http_session_access import require_session_action
from ..http.route_context import RouteContext
from ..http.schemas import StrictModel
from .project_space import clear_project_files, project_sizes, project_space
from .working_files import ProjectBusy

SpaceKind = Literal["working", "joined", "exports", "edits", "recordings", "sources", "other"]


class ProjectSizes(StrictModel):
    sizes: dict[str, int]


class ProjectSpaceGroup(StrictModel):
    kind: SpaceKind
    bytes: int
    files: int
    can_be_made_again: bool


class ProjectSpace(StrictModel):
    bytes: int
    groups: list[ProjectSpaceGroup]


class ProjectSpaceClear(StrictModel):
    kind: Literal["working", "joined"]


class ProjectSpaceCleared(StrictModel):
    freed_bytes: int
    kept: int
    reason: str | None
    space: ProjectSpace


PROJECT_SPACE_SCHEMAS = {
    "ProjectSizes": ProjectSizes,
    "ProjectSpace": ProjectSpace,
    "ProjectSpaceClear": ProjectSpaceClear,
    "ProjectSpaceCleared": ProjectSpaceCleared,
}


def register_project_space_routes(app: DomainBlueprints, context: RouteContext) -> None:
    services = context.services
    database = services.database
    require_scope = context.guards.require_scope
    error_response = context.guards.error_response

    @app.get("/api/v1/project-sizes")
    @require_scope("app.read")
    def project_sizes_get():
        access = context.guards.access_context()
        with database.snapshot_session() as session:
            return jsonify({"sizes": project_sizes(session, access)})

    @app.get("/api/v1/sessions/<session_id>/space")
    @require_scope("app.read")
    @require_session_action(context, ProjectAction.READ)
    def project_space_get(session_id: str):
        with database.snapshot_session() as session:
            return jsonify(project_space(session, session_id))

    @app.post("/api/v1/sessions/<session_id>/space/clear")
    @require_scope("app.write")
    @require_session_action(context, ProjectAction.EDIT)
    def project_space_clear(session_id: str):
        body = ProjectSpaceClear.model_validate(request.get_json(silent=True) or {})
        try:
            cleared = clear_project_files(services.artifacts, services.paths, session_id, body.kind)
        except ProjectBusy as error:
            return error_response("project_busy", str(error), 409)
        with database.snapshot_session() as session:
            return jsonify({**cleared, "space": project_space(session, session_id)})


def _answer(schema: str, description: str) -> dict:
    return {
        "description": description,
        "content": {"application/json": {"schema": {"$ref": f"#/components/schemas/{schema}"}}},
    }


def project_space_paths() -> dict:
    project = {
        "name": "sessionId",
        "in": "path",
        "required": True,
        "schema": {"type": "string"},
    }
    refused = {
        "401": {"description": "Authentication required."},
        "403": {"description": "Not allowed in this project."},
        "404": {"description": "Project not found."},
    }
    return {
        "/api/v1/project-sizes": {
            "get": {
                "operationId": "getProjectSizes",
                "summary": "How many bytes each project takes",
                "responses": {
                    "200": _answer("ProjectSizes", "The bytes by project."),
                    "401": refused["401"],
                },
            }
        },
        "/api/v1/sessions/{sessionId}/space": {
            "get": {
                "operationId": "getProjectSpace",
                "parameters": [project],
                "summary": "What takes the space in a project, by kind of file",
                "responses": {"200": _answer("ProjectSpace", "The space."), **refused},
            },
        },
        "/api/v1/sessions/{sessionId}/space/clear": {
            "post": {
                "operationId": "clearProjectSpace",
                "parameters": [project],
                "summary": "Remove the files of one kind that can be made again",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/ProjectSpaceClear"}
                        }
                    },
                },
                "responses": {
                    "200": _answer("ProjectSpaceCleared", "What became free, and what is left."),
                    **refused,
                    "409": {"description": "A job of the project is waiting or at work."},
                    "422": {"description": "Invalid request."},
                },
            },
        },
    }
