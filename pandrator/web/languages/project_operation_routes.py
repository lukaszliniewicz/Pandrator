"""Authenticated selected-language operation routes and portable OpenAPI fragments."""

from __future__ import annotations

from typing import Literal

from flask import jsonify, request
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, ValidationError

from ..http.idempotency import IdempotencyConflict, IdempotencyInProgress
from ..http.request_errors import error_message, not_found_response, validation_error_message
from ..settings.settings_policy import RevisionConflict
from ..workflow.workflow_plans import WorkflowPlanError
from .project_operations import ProjectOperationError, TranslationProjectOperationService


class OperationPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    selected_branch_ids: list[StrictStr] = Field(min_length=1, max_length=20)
    expected_project_revision: StrictInt = Field(ge=1)
    action: Literal["translate", "generate", "export", "refresh_outputs"]
    export_kind: Literal["configured", "subtitles"] = "configured"
    expected_translation_artifact_ids: dict[str, StrictStr] | None = Field(
        default=None, max_length=20
    )
    outputs: list[Literal["dub_audio", "dub_video", "subtitles"]] | None = Field(
        default=None, min_length=1, max_length=3
    )
    override_hold_ids: list[StrictStr] | None = Field(default=None, max_length=50)
    override_note: StrictStr | None = None
    mode: Literal["missing", "all"] = "missing"


class OperationExecuteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preview_digest: StrictStr = Field(min_length=64, max_length=64, pattern="^[0-9a-f]{64}$")
    accepted_confirmations: list[StrictStr] = Field(default_factory=list, max_length=20)


class OperationCancelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OperationRetryPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_project_revision: StrictInt = Field(ge=1)


class ProjectOperationLine(BaseModel):
    """One operation in the list of a project, without what its preview captured."""

    model_config = ConfigDict(extra="forbid")

    id: str
    action: Literal["translate", "generate", "export", "refresh_outputs"]
    status: str = Field(
        description="preview, running, canceling, completed, partial, failed or canceled."
    )
    created_at: str
    expires_at: str = Field(description="Until then a preview can be executed.")
    finished_at: str | None
    eligible_count: int = Field(description="Languages it works on.")
    skipped_count: int
    existing_count: int
    completed_count: int
    failed_count: int


class ProjectOperationsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[ProjectOperationLine]


PROJECT_OPERATION_SCHEMAS = {
    model.__name__: model
    for model in (
        ProjectOperationLine,
        ProjectOperationsResponse,
        OperationPreviewRequest,
        OperationExecuteRequest,
        OperationCancelRequest,
        OperationRetryPreviewRequest,
    )
}


def project_operation_paths() -> dict:
    specs = (
        (
            "/api/v1/translation-projects/{projectId}/operations",
            "get",
            "listTranslationProjectOperations",
            None,
            "app.read",
            "List the operations that this principal began in the project, newest first: action, state, times and counts. Previews that ran out are left out; the single read gives the details.",
        ),
        (
            "/api/v1/translation-projects/{projectId}/operations/preview",
            "post",
            "previewTranslationProjectOperation",
            OperationPreviewRequest,
            "app.read",
            "Create a job-free, principal-bound preview for selected language branches. Blocked branches are skipped; inputs, settings and required confirmations are captured for 30 minutes.",
        ),
        (
            "/api/v1/translation-project-operations/{operationId}/execute",
            "post",
            "executeTranslationProjectOperation",
            OperationExecuteRequest,
            "app.write",
            "Submit eligible captured children sequentially through existing workflow or reviewed-generation authorities. Exact replay recovers committed children without duplicate jobs.",
        ),
        (
            "/api/v1/translation-project-operations/{operationId}",
            "get",
            "getTranslationProjectOperation",
            None,
            "app.read",
            "Read redacted progress and results derived from existing jobs, generation runs and produced artifacts. Passive translation dispatch remains awaiting_agent with manual resume information.",
        ),
        (
            "/api/v1/translation-project-operations/{operationId}/cancel",
            "post",
            "cancelTranslationProjectOperation",
            OperationCancelRequest,
            "app.write",
            "Durably block pending children and request cancellation of supported active queue work, including committed children not yet linked after a crash. Completed work and passive dispatch authority are preserved.",
        ),
        (
            "/api/v1/translation-project-operations/{operationId}/retry-preview",
            "post",
            "retryTranslationProjectOperationPreview",
            OperationRetryPreviewRequest,
            "app.read",
            "Create a new preview with fresh guards/settings for failed, blocked or canceled eligible children. Successful children are retained; active or partial passive translation work requires manual resume.",
        ),
    )
    paths = {}
    for path, method, operation_id, model, scope, description in specs:
        path_name = "projectId" if "{projectId}" in path else "operationId"
        parameters = [
            {"name": path_name, "in": "path", "required": True, "schema": {"type": "string"}}
        ]
        entry = {
            "operationId": operation_id,
            "description": description,
            "security": [{"cookieAuth": []}, {"bearerToken": []}],
            "x-required-scopes": (
                {
                    "previewTranslationProjectOperation": ["app.read", "app.run"],
                    "retryTranslationProjectOperationPreview": ["app.read", "app.run"],
                    "executeTranslationProjectOperation": ["app.read", "app.write", "app.run"],
                    "cancelTranslationProjectOperation": ["app.read", "app.write", "app.cancel"],
                }.get(operation_id, [scope])
            ),
            "parameters": parameters,
            "responses": {
                "200": {"description": "Redacted durable operation and live child states"},
                "201": {"description": "Created operation preview; no jobs submitted"},
                "202": {"description": "Eligible child work submitted or recovered"},
                "400": {"description": "Missing or invalid idempotency key"},
                "404": {"description": "Operation not found or belongs to another principal"},
                "409": {
                    "description": "Expired/stale preview, target mismatch, confirmation or idempotency conflict"
                },
                "422": {"description": "Invalid selection or request"},
            },
        }
        if model:
            parameters.append(
                {
                    "name": "Idempotency-Key",
                    "in": "header",
                    "required": True,
                    "schema": {"type": "string", "minLength": 8, "maxLength": 200},
                }
            )
            entry["requestBody"] = {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {"$ref": f"#/components/schemas/{model.__name__}"},
                    }
                },
            }
        paths.setdefault(path, {})[method] = entry
    listed = paths["/api/v1/translation-projects/{projectId}/operations"]["get"]
    listed["parameters"].append(
        {
            "name": "limit",
            "in": "query",
            "required": False,
            "schema": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
        }
    )
    listed["responses"] = {
        "200": {
            "description": "The operations, newest first",
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/ProjectOperationsResponse"}
                }
            },
        },
        "404": {"description": "Project not found"},
        "422": {"description": "Invalid limit"},
    }
    return paths


def register_project_operation_routes(app, context) -> None:
    services = context.services
    operations = TranslationProjectOperationService(services)

    def invoke(model, callback, status):
        if request.content_length is not None and request.content_length > 128 * 1024:
            return context.guards.error_response(
                "request_too_large", "The operation request exceeds the size limit.", 413
            )
        try:
            payload = model.model_validate(request.get_json(silent=True) or {}) if model else None
            principal = context.guards.principal()
            assert principal is not None
            target = services.identity.snapshot(observed_origin=request.url_root).model_dump(
                mode="json"
            )
            result = callback(payload, principal, target)
        except ValidationError as error:
            return context.guards.error_response(
                "validation_error", validation_error_message(error), 422
            )
        except (IdempotencyConflict, IdempotencyInProgress) as error:
            return context.guards.error_response(error.code, services.redactor.redact(error), 409)
        except (ProjectOperationError, WorkflowPlanError) as error:
            details = getattr(error, "details", None)
            return context.guards.error_response(
                error.code,
                services.redactor.redact(error),
                error.status_code,
                details=details or None,
            )
        except RevisionConflict as error:
            return context.guards.error_response(
                "revision_conflict", services.redactor.redact(error), 409
            )
        except KeyError as error:
            return not_found_response(
                error, "Project or branch not found.", context.guards.error_response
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
        return jsonify(result), status

    @app.get("/api/v1/translation-projects/<project_id>/operations")
    @context.guards.require_scope("app.read")
    def project_operations_list(project_id):
        def read(_body, principal, target):
            try:
                limit = int(request.args.get("limit", "20"))
            except ValueError:
                limit = 0
            if not 1 <= limit <= 100:
                raise ValueError("limit must be a whole number from 1 to 100.")
            return operations.recent(
                project_id, principal=principal, target_identity=target, limit=limit
            )

        return invoke(None, read, 200)

    @app.post("/api/v1/translation-projects/<project_id>/operations/preview")
    @context.guards.require_scope("app.run")
    def project_operation_preview(project_id):
        return invoke(
            OperationPreviewRequest,
            lambda body, principal, target: operations.preview(
                project_id,
                body.selected_branch_ids,
                expected_project_revision=body.expected_project_revision,
                action=body.action,
                export_kind=body.export_kind,
                expected_translation_artifact_ids=body.expected_translation_artifact_ids,
                outputs=body.outputs,
                override_hold_ids=body.override_hold_ids or [],
                override_note=body.override_note or "",
                mode=body.mode,
                principal=principal,
                target_identity=target,
                idempotency_key=request.headers.get("Idempotency-Key"),
            ),
            201,
        )

    @app.post("/api/v1/translation-project-operations/<operation_id>/execute")
    @context.guards.require_scope("app.write")
    def project_operation_execute(operation_id):
        return invoke(
            OperationExecuteRequest,
            lambda body, principal, target: operations.execute(
                operation_id,
                body.preview_digest,
                body.accepted_confirmations,
                principal=principal,
                target_identity=target,
                idempotency_key=request.headers.get("Idempotency-Key"),
            ),
            202,
        )

    @app.get("/api/v1/translation-project-operations/<operation_id>")
    @context.guards.require_scope("app.read")
    def project_operation_get(operation_id):
        return invoke(
            None,
            lambda _body, principal, target: operations.get(
                operation_id,
                principal=principal,
                target_identity=target,
            ),
            200,
        )

    @app.post("/api/v1/translation-project-operations/<operation_id>/cancel")
    @context.guards.require_scope("app.cancel")
    def project_operation_cancel(operation_id):
        return invoke(
            OperationCancelRequest,
            lambda _body, principal, target: operations.cancel(
                operation_id,
                principal=principal,
                target_identity=target,
                idempotency_key=request.headers.get("Idempotency-Key"),
            ),
            200,
        )

    @app.post("/api/v1/translation-project-operations/<operation_id>/retry-preview")
    @context.guards.require_scope("app.run")
    def project_operation_retry_preview(operation_id):
        return invoke(
            OperationRetryPreviewRequest,
            lambda body, principal, target: operations.retry_preview(
                operation_id,
                expected_project_revision=body.expected_project_revision,
                principal=principal,
                target_identity=target,
                idempotency_key=request.headers.get("Idempotency-Key"),
            ),
            201,
        )
