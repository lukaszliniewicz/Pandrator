"""Authenticated routes and OpenAPI fragments for project export bundles."""

from __future__ import annotations

from flask import jsonify, request
from pydantic import BaseModel, ConfigDict, Field, StrictStr, ValidationError

from ..access.contracts import ProjectAction
from ..access.translation_project_policy import require_translation_project_access
from ..http.idempotency import IdempotencyConflict, IdempotencyInProgress
from ..http.request_errors import error_message, not_found_response, validation_error_message
from ..http.schemas import StrictModel
from ..settings.settings_policy import RevisionConflict
from .project_export_bundles import (
    ProjectExportBundleError,
    ProjectExportBundleService,
)
from .project_export_files import delete_project_export, project_export_files
from .project_operations import ProjectOperationError


class ProjectExportBundleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_manifest_digest: StrictStr = Field(
        min_length=64,
        max_length=64,
        pattern="^[0-9a-f]{64}$",
    )


class ProjectExportFile(StrictModel):
    artifact_id: str
    created_at: str
    size_bytes: int


class ProjectExportFiles(StrictModel):
    items: list[ProjectExportFile]


PROJECT_EXPORT_BUNDLE_SCHEMAS = {
    ProjectExportFiles.__name__: ProjectExportFiles,
    ProjectExportBundleRequest.__name__: ProjectExportBundleRequest,
}


def project_export_bundle_paths() -> dict:
    operation_path = "/api/v1/translation-project-operations/{operationId}/exports"
    files_path = "/api/v1/translation-projects/{projectId}/exports"
    project = {
        "name": "projectId",
        "in": "path",
        "required": True,
        "schema": {"type": "string"},
    }
    file = {**project, "name": "artifactId"}
    files = {
        "200": {
            "description": "The ZIPs of this project",
            "content": {
                "application/json": {"schema": {"$ref": "#/components/schemas/ProjectExportFiles"}}
            },
        },
        "404": {"description": "Project or ZIP not found"},
    }
    return {
        files_path: {
            "get": {
                "operationId": "listTranslationProjectExports",
                "summary": "The ZIPs that were made of a project's exports",
                "security": [{"cookieAuth": []}, {"bearerToken": []}],
                "x-required-scopes": ["app.read"],
                "parameters": [project],
                "responses": files,
            }
        },
        f"{files_path}/{{artifactId}}": {
            "delete": {
                "operationId": "deleteTranslationProjectExport",
                "summary": "Delete such a ZIP; the exports in it stay",
                "security": [{"cookieAuth": []}, {"bearerToken": []}],
                "x-required-scopes": ["app.write"],
                "parameters": [project, file],
                "responses": {**files, "409": {"description": "The ZIP is in use"}},
            }
        },
        f"{operation_path}/manifest": {
            "get": {
                "operationId": "getTranslationProjectExportManifest",
                "description": (
                    "Return a redacted, versioned manifest for every selected language, "
                    "including incomplete states and verified artifact hashes."
                ),
                "security": [{"cookieAuth": []}, {"bearerToken": []}],
                "x-required-scopes": ["app.read"],
                "parameters": [
                    {
                        "name": "operationId",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string"},
                    }
                ],
                "responses": {
                    "200": {"description": "Versioned project export manifest"},
                    "404": {"description": "Operation not found or unavailable to this user"},
                    "409": {"description": "Operation target or export action is incompatible"},
                },
            }
        },
        f"{operation_path}/bundle": {
            "post": {
                "operationId": "requestTranslationProjectExportBundle",
                "description": (
                    "Queue or recover a durable ZIP bundle only when every selected export "
                    "is complete and still matches its recorded managed-file hash."
                ),
                "security": [{"cookieAuth": []}, {"bearerToken": []}],
                "x-required-scopes": ["app.read", "app.write", "app.run"],
                "parameters": [
                    {
                        "name": "operationId",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string"},
                    },
                    {
                        "name": "Idempotency-Key",
                        "in": "header",
                        "required": True,
                        "schema": {"type": "string", "minLength": 8, "maxLength": 200},
                    },
                ],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/ProjectExportBundleRequest"}
                        }
                    },
                },
                "responses": {
                    "200": {"description": "Matching cached bundle and manifest artifacts"},
                    "202": {"description": "Bundle job queued, running or recovered"},
                    "400": {"description": "Missing or invalid idempotency key"},
                    "404": {"description": "Operation not found or unavailable to this user"},
                    "409": {"description": "Incomplete, stale or unavailable bundle inputs"},
                    "422": {"description": "Invalid bundle request"},
                },
            }
        },
    }


def register_project_export_bundle_routes(app, context) -> None:
    services = context.services
    bundles = ProjectExportBundleService(services)

    def invoke(operation_id, model, callback):
        if request.content_length is not None and request.content_length > 16 * 1024:
            return context.guards.error_response(
                "request_too_large", "The project export request exceeds the size limit.", 413
            )
        try:
            principal = context.guards.principal()
            assert principal is not None
            target = services.identity.snapshot(observed_origin=request.url_root).model_dump(
                mode="json"
            )
            with services.database.snapshot_session() as db:
                bundles.operations.require_export_operation_access(
                    db,
                    operation_id,
                    principal,
                    target,
                    ProjectAction.RUN if model else ProjectAction.READ,
                    write=model is not None,
                )
            payload = model.model_validate(request.get_json(silent=True) or {}) if model else None
            result = callback(payload, principal, target)
        except ValidationError as error:
            return context.guards.error_response(
                "validation_error", validation_error_message(error), 422
            )
        except (IdempotencyConflict, IdempotencyInProgress) as error:
            return context.guards.error_response(error.code, services.redactor.redact(error), 409)
        except ProjectExportBundleError as error:
            return context.guards.error_response(
                error.code,
                services.redactor.redact(error),
                error.status_code,
                services.redactor.redact_value(error.details),
            )
        except ProjectOperationError as error:
            return context.guards.error_response(
                error.code,
                services.redactor.redact(error),
                error.status_code,
                services.redactor.redact_value(error.details),
            )
        except RevisionConflict as error:
            return context.guards.error_response(
                "revision_conflict", services.redactor.redact(error), 409
            )
        except KeyError as error:
            return not_found_response(
                error, "Project operation not found.", context.guards.error_response
            )
        except ValueError as error:
            code = (
                "idempotency_key_required"
                if "Idempotency-Key" in str(error)
                else "validation_error"
            )
            return context.guards.error_response(
                code,
                services.redactor.redact(error_message(error)),
                400 if code == "idempotency_key_required" else 422,
            )
        if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], int):
            body, status_code = result
            return jsonify(body), status_code
        return jsonify(result), 200

    def files_answer(db, project_id):
        return jsonify({"items": project_export_files(db, project_id)})

    @app.get("/api/v1/translation-projects/<project_id>/exports")
    @context.guards.require_scope("app.read")
    def project_export_files_get(project_id):
        with services.database.snapshot_session() as db:
            require_translation_project_access(
                db, context.guards.access_context(), project_id, ProjectAction.READ
            )
            return files_answer(db, project_id)

    @app.delete("/api/v1/translation-projects/<project_id>/exports/<artifact_id>")
    @context.guards.require_scope("app.write")
    def project_export_file_delete(project_id, artifact_id):
        try:
            with services.database.immediate_session() as db:
                require_translation_project_access(
                    db, context.guards.access_context(), project_id, ProjectAction.EDIT
                )
                delete_project_export(db, services.paths, project_id, artifact_id)
                db.flush()
                return files_answer(db, project_id)
        except KeyError as error:
            return not_found_response(error, "ZIP not found.", context.guards.error_response)
        except ValueError as error:
            return context.guards.error_response("export_in_use", str(error), 409)

    @app.get("/api/v1/translation-project-operations/<operation_id>/exports/manifest")
    @context.guards.require_scope("app.read")
    def project_export_manifest(operation_id):
        return invoke(
            operation_id,
            None,
            lambda _body, principal, target: bundles.manifest(operation_id, principal, target),
        )

    @app.post("/api/v1/translation-project-operations/<operation_id>/exports/bundle")
    @context.guards.require_scope("app.read", "app.write", "app.run")
    def project_export_bundle(operation_id):
        return invoke(
            operation_id,
            ProjectExportBundleRequest,
            lambda body, principal, target: bundles.request_bundle(
                operation_id,
                body.expected_manifest_digest,
                principal=principal,
                target_identity=target,
                idempotency_key=request.headers.get("Idempotency-Key"),
            ),
        )
