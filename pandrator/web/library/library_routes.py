"""Backing up the whole library, and restoring it."""

from __future__ import annotations

from typing import Any, Literal

from flask import jsonify, request
from pydantic import Field

from ..access.purge_policy import require_purge_policy_administration
from ..http.domain_blueprints import DomainBlueprints
from ..http.route_context import RouteContext
from ..http.schemas import StrictModel
from .contents import LibraryCopyError
from .restore import about, look_at_backup

_SECURITY = [{"cookieAuth": []}, {"bearerToken": []}, {"nativeOAuth": ["app.admin"]}]


class LibraryTask(StrictModel):
    kind: Literal["backup", "restore", "delete"]
    stage: Literal["counting", "files", "database", "finishing"]
    done_bytes: int
    total_bytes: int


class LastLibraryBackup(StrictModel):
    folder: str
    finished_at: str
    bytes: int
    files: int
    missing: int
    work_only: bool
    keys: bool


class LibraryBackup(StrictModel):
    folder: str
    created_at: str
    version: str
    projects: int
    bytes: int
    files: int
    missing: int
    work_only: bool
    keys: bool


class WaitingLibraryRestore(LibraryBackup):
    error: str | None


class ReplacedLibrary(StrictModel):
    name: str
    bytes: int


class LibraryTasksState(StrictModel):
    running: LibraryTask | None
    error: str | None
    last_backup: LastLibraryBackup | None
    waiting_restore: WaitingLibraryRestore | None
    replaced: list[ReplacedLibrary]


class LibraryBackupStart(StrictModel):
    folder: str = Field(min_length=1, max_length=2000)
    work_only: bool = False
    keys: bool = False


class LibraryBackupFolder(StrictModel):
    folder: str = Field(min_length=1, max_length=2000)


LIBRARY_SCHEMAS = {
    "LibraryTasksState": LibraryTasksState,
    "LibraryBackup": LibraryBackup,
    "LibraryBackupStart": LibraryBackupStart,
    "LibraryBackupFolder": LibraryBackupFolder,
}


def register_library_routes(app: DomainBlueprints, context: RouteContext) -> None:
    services = context.services
    tasks = services.library_tasks
    require_scope = context.guards.require_scope
    error_response = context.guards.error_response

    def require_administrator() -> None:
        with services.database.snapshot_session() as session:
            require_purge_policy_administration(session)

    def refused(error: LibraryCopyError):
        return error_response("library_copy_refused", str(error), 409)

    @app.get("/api/v1/library-copies")
    @require_scope("app.admin")
    def library_copies_get():
        require_administrator()
        return jsonify(_state(tasks.state()))

    @app.post("/api/v1/library-copies/backup")
    @require_scope("app.admin")
    def library_backup_start():
        require_administrator()
        body = LibraryBackupStart.model_validate(request.get_json(silent=True) or {})
        try:
            tasks.back_up(body.folder, work_only=body.work_only, keys=body.keys)
        except LibraryCopyError as error:
            return refused(error)
        return jsonify(_state(tasks.state())), 202

    @app.post("/api/v1/library-copies/look")
    @require_scope("app.admin")
    def library_backup_look():
        require_administrator()
        body = LibraryBackupFolder.model_validate(request.get_json(silent=True) or {})
        try:
            return jsonify(about(*look_at_backup(body.folder)))
        except LibraryCopyError as error:
            return refused(error)

    @app.post("/api/v1/library-copies/restore")
    @require_scope("app.admin")
    def library_restore_start():
        require_administrator()
        body = LibraryBackupFolder.model_validate(request.get_json(silent=True) or {})
        try:
            look_at_backup(body.folder)
            tasks.restore(body.folder)
        except LibraryCopyError as error:
            return refused(error)
        return jsonify(_state(tasks.state())), 202

    @app.post("/api/v1/library-copies/stop")
    @require_scope("app.admin")
    def library_copies_stop():
        require_administrator()
        tasks.stop()
        return jsonify(_state(tasks.state()))

    @app.delete("/api/v1/library-copies/replaced/<name>")
    @require_scope("app.admin")
    def library_replaced_delete(name: str):
        require_administrator()
        try:
            tasks.delete_replaced(name)
        except KeyError:
            return error_response("not_found", "There is no such folder.", 404)
        except LibraryCopyError as error:
            return refused(error)
        return jsonify(_state(tasks.state())), 202


def _state(state: dict[str, Any]) -> dict[str, Any]:
    waiting = state["waiting_restore"]
    if waiting is not None:
        shown = WaitingLibraryRestore.model_fields
        state["waiting_restore"] = {name: waiting[name] for name in shown}
    return state


def library_paths() -> dict:
    def answer(status: str, schema: str, description: str) -> dict:
        return {
            status: {
                "description": description,
                "content": {
                    "application/json": {"schema": {"$ref": f"#/components/schemas/{schema}"}}
                },
            },
            "401": {"description": "Authentication required."},
            "403": {"description": "Administrators only."},
        }

    def asks(schema: str) -> dict:
        return {
            "required": True,
            "content": {"application/json": {"schema": {"$ref": f"#/components/schemas/{schema}"}}},
        }

    refused = {
        "409": {"description": "Not possible with this folder, or now; the message says why."},
        "422": {"description": "Invalid request."},
    }
    state = "LibraryTasksState"
    return {
        "/api/v1/library-copies": {
            "get": {
                "operationId": "getLibraryCopies",
                "summary": "The last backup, and what is being copied",
                "security": _SECURITY,
                "responses": answer("200", state, "How things stand."),
            }
        },
        "/api/v1/library-copies/backup": {
            "post": {
                "operationId": "backUpLibrary",
                "summary": "Copy the library into a folder of the computer Pandrator runs on",
                "description": "A second backup into the same folder copies only what is new.",
                "security": _SECURITY,
                "requestBody": asks("LibraryBackupStart"),
                "responses": {**answer("202", state, "Under way."), **refused},
            }
        },
        "/api/v1/library-copies/look": {
            "post": {
                "operationId": "lookAtLibraryBackup",
                "summary": "What the backup in a folder has",
                "security": _SECURITY,
                "requestBody": asks("LibraryBackupFolder"),
                "responses": {**answer("200", "LibraryBackup", "The backup."), **refused},
            }
        },
        "/api/v1/library-copies/restore": {
            "post": {
                "operationId": "restoreLibrary",
                "summary": "Copy a backup beside the library; the next start puts it in place",
                "security": _SECURITY,
                "requestBody": asks("LibraryBackupFolder"),
                "responses": {**answer("202", state, "Under way."), **refused},
            }
        },
        "/api/v1/library-copies/stop": {
            "post": {
                "operationId": "stopLibraryCopy",
                "summary": "Stop what is running, or give up a restore that waits",
                "security": _SECURITY,
                "responses": answer("200", state, "How things stand."),
            }
        },
        "/api/v1/library-copies/replaced/{name}": {
            "delete": {
                "operationId": "deleteReplacedLibrary",
                "summary": "Delete the library that a restore has put aside",
                "security": _SECURITY,
                "parameters": [
                    {"name": "name", "in": "path", "required": True, "schema": {"type": "string"}}
                ],
                "responses": {
                    **answer("202", state, "Under way."),
                    **refused,
                    "404": {"description": "No such folder."},
                },
            }
        },
    }
