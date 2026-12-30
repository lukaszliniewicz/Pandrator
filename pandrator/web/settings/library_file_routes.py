"""How large the library's file is, and the wish to make it smaller at the next start."""

from __future__ import annotations

from flask import jsonify, request

from ..access.purge_policy import require_purge_policy_administration
from ..db.compaction import ask_for_compaction, library_file
from ..http.domain_blueprints import DomainBlueprints
from ..http.route_context import RouteContext
from ..http.schemas import StrictModel

_SECURITY = [{"cookieAuth": []}, {"bearerToken": []}, {"nativeOAuth": ["app.admin"]}]


class LibraryFile(StrictModel):
    bytes: int
    unused_bytes: int
    free_disk_bytes: int
    needed_disk_bytes: int
    enough_room: bool
    compact_at_next_start: bool


class LibraryFileUpdate(StrictModel):
    compact_at_next_start: bool


LIBRARY_FILE_SCHEMAS = {"LibraryFile": LibraryFile, "LibraryFileUpdate": LibraryFileUpdate}


def register_library_file_routes(app: DomainBlueprints, context: RouteContext) -> None:
    database, paths = context.services.database, context.services.paths
    require_scope = context.guards.require_scope

    @app.get("/api/v1/library-file")
    @require_scope("app.admin")
    def library_file_get():
        with database.snapshot_session() as session:
            require_purge_policy_administration(session)
        return jsonify(library_file(database, paths))

    @app.put("/api/v1/library-file")
    @require_scope("app.admin")
    def library_file_put():
        with database.snapshot_session() as session:
            require_purge_policy_administration(session)
        body = LibraryFileUpdate.model_validate(request.get_json(silent=True) or {})
        ask_for_compaction(database, body.compact_at_next_start)
        return jsonify(library_file(database, paths))


def library_file_paths() -> dict:
    answers = {
        "200": {
            "description": "The library's file.",
            "content": {
                "application/json": {"schema": {"$ref": "#/components/schemas/LibraryFile"}}
            },
        },
        "401": {"description": "Authentication required."},
        "403": {"description": "Administrators only."},
    }
    return {
        "/api/v1/library-file": {
            "get": {
                "operationId": "getLibraryFile",
                "summary": "The size of the library's file, and how much of it is unused",
                "security": _SECURITY,
                "responses": answers,
            },
            "put": {
                "operationId": "updateLibraryFile",
                "summary": "Ask for the file to be made smaller at the next start, or take that back",
                "security": _SECURITY,
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/LibraryFileUpdate"}
                        }
                    },
                },
                "responses": {**answers, "422": {"description": "Invalid request."}},
            },
        }
    }
