"""Authenticated translation-project HTTP endpoints and OpenAPI fragments."""

from __future__ import annotations

import errno
import shutil
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Literal
from uuid import UUID

from flask import current_app, jsonify, request
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    ValidationError,
    field_validator,
    model_validator,
)
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ..access.contracts import AccessContext, AccessDenied, ProjectAction, ProjectNotFound
from ..access.session_policy import require_session_access
from ..access.translation_project_policy import require_translation_project_access
from ..db.models import TranslationBranchHold, TranslationProjectBranch
from ..http.http_serialization import job_payload
from ..http.idempotency import IdempotencyConflict, IdempotencyInProgress
from ..http.request_errors import error_message, not_found_response
from ..jobs.review_holds import (
    HoldRevisionConflict,
    ReviewHoldLimit,
    create_hold,
    hold_payload,
    holds_for_branch,
    normalize_expiry,
    open_work_for_session,
    release_hold,
)
from ..sessions.session_routes import session_project_memberships
from ..settings.project_settings_policy import public_project_settings
from ..settings.settings_policy import RevisionConflict
from ..subtitles.subtitle_attribution import attribution_from_principal
from .project_readiness import enrich_project_payload
from .translation_branch_outputs import OUTPUT_KINDS, list_branch_outputs
from .translation_branch_passages import (
    BranchPassageWriter,
    HeadMoved,
    NoSelectedTranslation,
    PassageInvalid,
    list_revisions,
    read_passages,
    resolve_branch,
)
from .translation_project_jobs import TRANSLATION_PROJECT_CREATE_JOB_KIND
from .translation_project_settings import patch_project_settings
from .translation_project_summary import get_compact_project, get_compact_session_project
from .translation_projects import (
    TranslationProjectConflict,
    create_branches_in_session,
    create_project_in_session,
    get_project,
    get_session_project,
    prepare_branch_files,
    rename_project_in_session,
    require_no_existing_project_or_work,
    update_project_source_in_session,
    validate_new_project_request,
)


class TranslationProjectCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    checkpoint_artifact_id: str = Field(min_length=1, max_length=80)
    name: str = Field(default="", max_length=255)
    expected_revision: int = Field(ge=1)
    create_planned_branches: bool = False
    # The web UI keeps the synchronous response; a caller that cannot wait for
    # every branch fork asks for a work handle instead.
    run_as_job: bool = False


class TranslationBranchTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_language: str = Field(min_length=2, max_length=40)
    name: str = Field(default="", max_length=255)
    carry_source_subtitle_settings: StrictBool = False


class TranslationBranchesCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1)
    targets: list[TranslationBranchTarget] = Field(min_length=1, max_length=20)


class TranslationProjectSourceUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1)
    expected_source_revision: int = Field(ge=1)
    checkpoint_artifact_id: str = Field(min_length=1, max_length=80)


class TranslationProjectRenameRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1, strict=True)
    name: str = Field(min_length=1, max_length=255)

    @field_validator("name", mode="before")
    @classmethod
    def trim_name(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class TranslationProjectSettingsPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    patch: dict[str, object] = Field(default_factory=dict)
    languages: list[str] | None = Field(default=None, min_length=1, max_length=50)
    exceptions: dict[str, dict[str, object]] = Field(default_factory=dict, max_length=50)
    expected_revisions: dict[str, int] | None = Field(default=None, max_length=50)


class BranchPassageWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=120)
    expected_text_sha256: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    # Length is judged on the trimmed text by the write itself, so an
    # over-long text answers passage_invalid rather than a schema error.
    text: str = Field(max_length=1_000_000)
    review_state: Literal["clear", "uncertain"] | None = None
    review_note: str | None = Field(default=None, max_length=4_000)


class BranchOnBehalfAcceptedBy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject: str = Field(min_length=1, max_length=191, pattern=r"^[A-Za-z0-9._:/-]+$")
    name: str = Field(min_length=1, max_length=120)


class BranchOnBehalfOf(BaseModel):
    model_config = ConfigDict(extra="forbid")

    system: str = Field(min_length=1, max_length=80)
    subject: str = Field(min_length=1, max_length=191, pattern=r"^[A-Za-z0-9._:/-]+$")
    name: str = Field(min_length=1, max_length=120)
    written_as: Literal["person", "model"]
    accepted_by: BranchOnBehalfAcceptedBy | None = None
    worker: str | None = Field(default=None, min_length=1, max_length=255)


class BranchPassagesWriteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_head_artifact_id: str = Field(min_length=1, max_length=80)
    expected_head_revision: int = Field(ge=1, strict=True)
    passages: list[BranchPassageWrite] = Field(min_length=1, max_length=5_000)
    rebase: Literal["none", "passages"]
    # Required, as section 7 shows it: an S3 write always asserts on whose
    # behalf it was written, person or model.
    on_behalf_of: BranchOnBehalfOf
    note: str = Field(default="", max_length=2_000)
    dry_run: StrictBool = False

    @model_validator(mode="after")
    def _unique_passages(self) -> "BranchPassagesWriteRequest":
        ids = [passage.id for passage in self.passages]
        if len(set(ids)) != len(ids):
            raise ValueError("Passage ids must be unique in one write.")
        return self


class RevisionAttributionActor(BaseModel):
    """The ``actor`` half of Attribution A, from the request's principal."""

    user_id: str
    via: Literal["browser", "token", "link"]
    token_id: str | None


class RevisionAttribution(BaseModel):
    """Attribution A as a revision stores it."""

    actor: RevisionAttributionActor
    on_behalf_of: BranchOnBehalfOf | None
    note: str


class BranchPassageHead(BaseModel):
    """The translation revision S2 serves and S3 writes onto."""

    artifact_id: str
    revision_id: str | None
    revision: int | None
    content_hash: str | None
    composition_hash: str | None
    created_at: str
    attribution: RevisionAttribution | None


class BranchPassageSource(BaseModel):
    artifact_id: str
    content_hash: str | None


class BranchPassageMedia(BaseModel):
    artifact_id: str
    kind: Literal["video", "audio"]
    mime_type: str
    media_edit_revision_id: str | None


class BranchPassage(BaseModel):
    """One passage of a translation revision, with its English beside it."""

    id: str
    ordinal: int
    start_ms: int
    end_ms: int
    text: str
    text_sha256: str
    source_text: str | None
    source_sha256: str | None
    speaker: str | None
    review_state: str
    review_note: str


class BranchPassagesResponse(BaseModel):
    """S2's answer."""

    branch_id: str
    session_id: str
    project_id: str
    source_language: str | None
    target_language: str | None
    head: BranchPassageHead
    source: BranchPassageSource
    media: BranchPassageMedia | None
    total: int
    offset: int
    limit: int
    passages: list[BranchPassage]


class BranchPassageConflict(BaseModel):
    id: str
    reason: Literal["changed", "gone"]
    current_text: str | None
    current_sha256: str | None


class BranchPassagesWriteResponse(BaseModel):
    """S3's answer, for a dry run and for a written revision alike."""

    head: BranchPassageHead
    applied: list[str]
    conflicts: list[BranchPassageConflict]
    rebased_from: str | None


class BranchPassageInvalidItem(BaseModel):
    id: str
    reason: Literal["unknown_passage", "empty", "too_long"]


class BranchPassageInvalidDetails(BaseModel):
    passages: list[BranchPassageInvalidItem]


class BranchPassageInvalidErrorBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: Literal["passage_invalid"]
    message: str
    details: BranchPassageInvalidDetails
    request_id: str


class BranchPassageInvalidError(BaseModel):
    error: BranchPassageInvalidErrorBody


class BranchPassageValidationErrorBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: Literal["validation_error"]
    message: str
    details: None = None
    request_id: str


class BranchPassageValidationError(BaseModel):
    """The request-validation failure answered before the writer runs."""

    error: BranchPassageValidationErrorBody


class BranchHeadMovedDetails(BaseModel):
    head: BranchPassageHead | None
    conflicts: list[BranchPassageConflict]


class BranchHeadMovedErrorBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: Literal["head_moved"]
    message: str
    details: BranchHeadMovedDetails
    request_id: str


class BranchHeadMovedError(BaseModel):
    error: BranchHeadMovedErrorBody


class BranchIdempotencyConflictDetails(BaseModel):
    retryable: bool


class BranchIdempotencyConflictErrorBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: Literal["idempotency_key_conflict"]
    message: str
    details: BranchIdempotencyConflictDetails
    request_id: str


class BranchIdempotencyConflictError(BaseModel):
    error: BranchIdempotencyConflictErrorBody


class BranchRevisionConflictErrorBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: Literal["revision_conflict"]
    message: str
    details: None = None
    request_id: str


class BranchRevisionConflictError(BaseModel):
    """A write that failed against a head that did not move."""

    error: BranchRevisionConflictErrorBody


class BranchRevisionItem(BaseModel):
    artifact_id: str
    revision: int | None
    created_at: str
    selected: bool
    attribution: RevisionAttribution | None


class BranchRevisionsResponse(BaseModel):
    """S4's answer, newest first."""

    items: list[BranchRevisionItem]


class BranchHoldOverride(BaseModel):
    operation_id: str
    note: str
    attribution: RevisionAttribution
    created_at: str


class BranchHold(BaseModel):
    """Shape H of the shared contract."""

    id: str
    revision: int
    holder: str
    ref: str
    label: str
    created_at: str
    expires_at: str | None
    released_at: str | None
    attribution: RevisionAttribution
    release_note: str | None
    release_attribution: RevisionAttribution | None
    overrides: list[BranchHoldOverride]


class BranchHoldWorkRun(BaseModel):
    id: str
    kind: str
    status: str


class BranchHoldWorkJob(BaseModel):
    id: str
    kind: str
    status: str


class BranchHoldOpenWork(BaseModel):
    dispatch_runs: list[BranchHoldWorkRun]
    jobs: list[BranchHoldWorkJob]


class BranchHoldResponse(BaseModel):
    """S5's answer for a created, replayed or released hold."""

    hold: BranchHold
    open_work: BranchHoldOpenWork | None = None


class BranchHoldCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    holder: str = Field(min_length=1, max_length=80)
    ref: str = Field(min_length=1, max_length=255)
    label: str = Field(min_length=1, max_length=120)
    expires_at: datetime | None = None
    request_key: UUID

    @field_validator("expires_at")
    @classmethod
    def expiry_is_representable(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        try:
            normalize_expiry(value)
        except (OverflowError, OSError, ValueError):
            raise ValueError("expires_at cannot be converted to a valid UTC time.") from None
        return value

    @field_validator("holder", "ref", "label")
    @classmethod
    def trim_hold_text(cls, value: str) -> str:
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("This field must contain 1 to its limit characters.")
        return trimmed


class BranchHoldReleaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1, strict=True)
    note: str = Field(min_length=1, max_length=2_000)

    @field_validator("note")
    @classmethod
    def trim_note(cls, value: str) -> str:
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("note must contain between 1 and 2000 characters.")
        return trimmed


class BranchHoldsResponse(BaseModel):
    holds: list[BranchHold]


class BranchOutput(BaseModel):
    artifact_id: str
    kind: Literal["dub_audio", "dub_video", "subtitles"]
    sha256: str
    size_bytes: int
    created_at: str
    source_translation_artifact_id: str | None
    source_translation_revision: int | None
    operation_id: str | None


class BranchOutputsResponse(BaseModel):
    """S7's answer, newest first."""

    items: list[BranchOutput]


PROJECT_SCHEMAS = {
    model.__name__: model
    for model in (
        TranslationProjectCreateRequest,
        TranslationBranchTarget,
        TranslationBranchesCreateRequest,
        TranslationProjectSourceUpdateRequest,
        TranslationProjectRenameRequest,
        TranslationProjectSettingsPatchRequest,
        BranchPassageWrite,
        BranchOnBehalfAcceptedBy,
        BranchOnBehalfOf,
        BranchPassagesWriteRequest,
        RevisionAttributionActor,
        RevisionAttribution,
        BranchPassageHead,
        BranchPassageSource,
        BranchPassageMedia,
        BranchPassage,
        BranchPassagesResponse,
        BranchPassageConflict,
        BranchPassagesWriteResponse,
        BranchPassageInvalidItem,
        BranchPassageInvalidDetails,
        BranchPassageInvalidErrorBody,
        BranchPassageInvalidError,
        BranchPassageValidationErrorBody,
        BranchPassageValidationError,
        BranchHeadMovedDetails,
        BranchHeadMovedErrorBody,
        BranchHeadMovedError,
        BranchIdempotencyConflictDetails,
        BranchIdempotencyConflictErrorBody,
        BranchIdempotencyConflictError,
        BranchRevisionConflictErrorBody,
        BranchRevisionConflictError,
        BranchRevisionItem,
        BranchRevisionsResponse,
        BranchHoldOverride,
        BranchHold,
        BranchHoldWorkRun,
        BranchHoldWorkJob,
        BranchHoldOpenWork,
        BranchHoldResponse,
        BranchHoldCreateRequest,
        BranchHoldReleaseRequest,
        BranchHoldsResponse,
        BranchOutput,
        BranchOutputsResponse,
    )
}


def translation_project_paths() -> dict:
    paths: dict = {}
    specifications = (
        (
            "/api/v1/sessions/{sessionId}/translation-project",
            "get",
            "getSessionTranslationProject",
            None,
        ),
        (
            "/api/v1/sessions/{sessionId}/translation-project",
            "post",
            "createSessionTranslationProject",
            TranslationProjectCreateRequest,
        ),
        ("/api/v1/translation-projects/{projectId}", "get", "getTranslationProject", None),
        (
            "/api/v1/translation-projects/{projectId}",
            "patch",
            "renameTranslationProject",
            TranslationProjectRenameRequest,
        ),
        (
            "/api/v1/translation-projects/{projectId}/settings/{section}",
            "patch",
            "patchTranslationProjectSettings",
            TranslationProjectSettingsPatchRequest,
        ),
        (
            "/api/v1/translation-projects/{projectId}/source",
            "post",
            "updateTranslationProjectSource",
            TranslationProjectSourceUpdateRequest,
        ),
        (
            "/api/v1/translation-projects/{projectId}/branches",
            "post",
            "createTranslationProjectBranches",
            TranslationBranchesCreateRequest,
        ),
        (
            "/api/v1/translation-branches/{branchId}/passages",
            "get",
            "getTranslationBranchPassages",
            None,
        ),
        (
            "/api/v1/translation-branches/{branchId}/passages",
            "post",
            "saveTranslationBranchPassages",
            BranchPassagesWriteRequest,
        ),
        (
            "/api/v1/translation-branches/{branchId}/revisions",
            "get",
            "listTranslationBranchRevisions",
            None,
        ),
    )
    for path, method, operation_id, model in specifications:
        write = method != "get"
        operation = {
            "operationId": operation_id,
            "security": [
                {"cookieAuth": []},
                {"bearerToken": []},
                {"nativeOAuth": ["app.write" if write else "app.read"]},
            ],
            "responses": {
                "200": {
                    "description": "Translation project state",
                    "content": {
                        "application/json": {
                            "schema": {"type": "object", "additionalProperties": True}
                        }
                    },
                },
                "404": {"description": "Session, checkpoint, or project not found"},
                "409": {"description": "Changed revision, source, or duplicate language"},
                "422": {"description": "Invalid project request"},
            },
        }
        if write:
            assert model is not None
            operation["parameters"] = [
                {
                    "name": "Idempotency-Key",
                    "in": "header",
                    "required": True,
                    "schema": {"type": "string", "minLength": 8, "maxLength": 200},
                }
            ]
            operation["requestBody"] = {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {"$ref": f"#/components/schemas/{model.__name__}"}
                    }
                },
            }
        else:
            operation["parameters"] = [
                {
                    "name": "view",
                    "in": "query",
                    "required": False,
                    "schema": {"type": "string", "enum": ["full", "compact"], "default": "full"},
                    "description": "Compact returns bounded metadata without branch readiness histories.",
                }
            ]
        paths.setdefault(path, {})[method] = operation
    create = paths["/api/v1/sessions/{sessionId}/translation-project"]["post"]
    create["responses"]["202"] = {
        "description": "Creation queued as durable work",
        "content": {
            "application/json": {"schema": {"type": "object", "additionalProperties": True}}
        },
    }
    create["responses"]["400"] = {"description": "An idempotency key is required or invalid"}
    create["responses"]["200"]["description"] = (
        "Translation project state; returned when run_as_job is false"
    )

    def body(description: str, *names: str) -> dict:
        reference = (
            {"$ref": f"#/components/schemas/{names[0]}"}
            if len(names) == 1
            else {"anyOf": [{"$ref": f"#/components/schemas/{name}"} for name in names]}
        )
        return {
            "description": description,
            "content": {"application/json": {"schema": reference}},
        }

    def paging(default_limit: int) -> list[dict]:
        return [
            {
                "name": "offset",
                "in": "query",
                "required": False,
                "schema": {"type": "integer", "minimum": 0, "default": 0},
            },
            {
                "name": "limit",
                "in": "query",
                "required": False,
                "schema": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 5_000,
                    "default": default_limit,
                },
            },
        ]

    passages = paths["/api/v1/translation-branches/{branchId}/passages"]
    passages["get"]["parameters"] = [
        *paging(200),
        {
            "name": "artifact_id",
            "in": "query",
            "required": False,
            "schema": {"type": "string", "minLength": 1, "maxLength": 80},
            "description": (
                "Read this revision instead of the live head. The response head then "
                "describes the requested revision, not the live write target."
            ),
        },
    ]
    passages["get"]["responses"] = {
        "200": body(
            "The head's passages with their English, paged; with artifact_id the "
            "requested revision's",
            "BranchPassagesResponse",
        ),
        "403": {"description": "Current action authority required"},
        "404": {"description": "Branch, artifact, or selected translation not found"},
        "422": {"description": "Invalid paging"},
    }
    passages["post"]["security"] = [
        {"cookieAuth": []},
        {"bearerToken": []},
        {"nativeOAuth": ["app.read", "app.write"]},
    ]
    passages["post"]["responses"] = {
        "200": body("Dry run: the sparse write as it would land", "BranchPassagesWriteResponse"),
        "201": body(
            "The written revision, or the live head for a write that changed nothing",
            "BranchPassagesWriteResponse",
        ),
        "400": {"description": "An idempotency key is required or invalid"},
        "403": {"description": "Current action authority required"},
        "404": {"description": "Branch not found"},
        "409": body(
            "The head moved, this key was used with another body, or the write "
            "failed against an unmoved head",
            "BranchHeadMovedError",
            "BranchIdempotencyConflictError",
            "BranchRevisionConflictError",
        ),
        "422": body(
            "Passages that cannot be written as sent, or an invalid request body",
            "BranchPassageInvalidError",
            "BranchPassageValidationError",
        ),
    }
    revisions = paths["/api/v1/translation-branches/{branchId}/revisions"]
    revisions["get"]["parameters"] = paging(50)
    revisions["get"]["responses"] = {
        "200": body(
            "The branch's translation revisions, newest first",
            "BranchRevisionsResponse",
        ),
        "403": {"description": "Current action authority required"},
        "404": {"description": "Branch not found"},
        "422": {"description": "Invalid paging"},
    }
    read_security = [
        {"cookieAuth": []},
        {"bearerToken": []},
        {"nativeOAuth": ["app.read"]},
    ]
    write_security = [
        {"cookieAuth": []},
        {"bearerToken": []},
        {"nativeOAuth": ["app.read", "app.write"]},
    ]
    holds = paths.setdefault("/api/v1/translation-branches/{branchId}/holds", {})
    holds["get"] = {
        "operationId": "listTranslationBranchHolds",
        "security": read_security,
        "parameters": [
            {
                "name": "include",
                "in": "query",
                "required": False,
                "schema": {"type": "string", "enum": ["live", "all"]},
                "description": "Use all to include released and expired holds.",
            }
        ],
        "responses": {
            "200": body(
                "The branch's live review holds, or every hold with include=all",
                "BranchHoldsResponse",
            ),
            "403": {"description": "Current action authority required"},
            "404": {"description": "Branch not found"},
            "422": {"description": "Invalid include value"},
        },
    }
    holds["post"] = {
        "operationId": "createTranslationBranchHold",
        "security": write_security,
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/BranchHoldCreateRequest"}
                }
            },
        },
        "responses": {
            "201": body("The created hold, or the stored hold for a replay", "BranchHoldResponse"),
            "403": {"description": "Current action authority required"},
            "404": {"description": "Branch not found"},
            "409": body(
                "This request_key was used with another body",
                "BranchIdempotencyConflictError",
            ),
            "422": body("Invalid hold request", "BranchPassageValidationError"),
        },
    }
    release = paths.setdefault("/api/v1/translation-branches/{branchId}/holds/{holdId}/release", {})
    release["post"] = {
        "operationId": "releaseTranslationBranchHold",
        "security": write_security,
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/BranchHoldReleaseRequest"}
                }
            },
        },
        "responses": {
            "200": body("The released hold", "BranchHoldResponse"),
            "403": {"description": "Current action authority required"},
            "404": {"description": "Branch or hold not found"},
            "409": body("The hold changed since it was read", "BranchRevisionConflictError"),
            "422": body("Invalid release request", "BranchPassageValidationError"),
        },
    }
    outputs = paths.setdefault("/api/v1/translation-branches/{branchId}/outputs", {})
    outputs["get"] = {
        "operationId": "listTranslationBranchOutputs",
        "security": read_security,
        "parameters": [
            {
                "name": "kind",
                "in": "query",
                "required": True,
                "schema": {"type": "string", "enum": list(OUTPUT_KINDS)},
            }
        ],
        "responses": {
            "200": body(
                "The branch's outputs of one kind with the translation each came from",
                "BranchOutputsResponse",
            ),
            "403": {"description": "Current action authority required"},
            "404": {"description": "Branch not found"},
            "422": {"description": "Invalid output kind"},
        },
    }
    return paths


class SessionIdGivenForProject(ProjectNotFound):
    """A session id reached a route that expects a translation project id."""

    def __init__(self, message: str) -> None:
        KeyError.__init__(self, message)
        self.message = message


def register_translation_project_routes(
    app,
    services,
    require_scope,
    error_response,
    principal,
    *,
    access_context: Callable[[], AccessContext],
) -> None:
    def failure(error: Exception):
        if isinstance(error, SessionIdGivenForProject):
            return error_response("not_found", error.message, 404)
        if isinstance(error, KeyError):
            return not_found_response(
                error, "Project, correction or file not found.", error_response
            )
        if isinstance(
            error,
            (
                RevisionConflict,
                TranslationProjectConflict,
                IdempotencyConflict,
                IdempotencyInProgress,
            ),
        ):
            return error_response("revision_conflict", str(error), 409)
        # The text of these names statements, values and folders of the server.
        if isinstance(error, IntegrityError):
            current_app.logger.warning("Languages not saved: %s", services.redactor.redact(error))
            return error_response(
                "revision_conflict",
                "Something else changed this project at the same moment. Load it again and "
                "repeat the change.",
                409,
            )
        if isinstance(error, FileNotFoundError):
            current_app.logger.warning("Languages not saved: %s", services.redactor.redact(error))
            return error_response(
                "checkpoint_missing",
                "A file that the languages are copied from is missing: the corrected subtitles "
                "or the recording. Restore it, or choose another corrected version.",
                409,
            )
        if isinstance(error, OSError):
            if error.errno == errno.ENOSPC:
                # Every full disk is answered in the same words.
                raise error
            current_app.logger.error("Languages not saved: %s", services.redactor.redact(error))
            return error_response(
                "storage_error",
                "Pandrator could not write the files of this project. Check the disk and the "
                "folder of its data, then try again.",
                500,
            )
        return error_response("validation_error", error_message(error), 422)

    def parsed(model):
        try:
            return model.model_validate(request.get_json(silent=True) or {}).model_dump()
        except ValidationError as error:
            return failure(error)

    def compact_view() -> bool:
        view = request.args.get("view", "full")
        if view not in {"full", "compact"}:
            raise ValueError("view must be full or compact.")
        return view == "compact"

    def authorize_branch_with_access(db, branch_id, action):
        branch = db.get(TranslationProjectBranch, branch_id)
        if branch is None:
            raise ProjectNotFound()
        access = require_translation_project_access(db, access_context(), branch.project_id, action)
        return branch, access

    def authorize_branch(db, branch_id, action):
        branch, _access = authorize_branch_with_access(db, branch_id, action)
        return branch

    def branch_page_params(default_limit: int) -> tuple[int, int]:
        try:
            offset = int(request.args.get("offset", "0"))
            limit = int(request.args.get("limit", str(default_limit)))
        except ValueError:
            raise ValueError("offset and limit must be integers.") from None
        if offset < 0 or not 1 <= limit <= 5_000:
            raise ValueError("offset must be at least 0 and limit between 1 and 5000.")
        return offset, limit

    def authorize(db, resource_id, *, session_resource, action):
        if session_resource:
            require_session_access(db, access_context(), resource_id, action)
            return
        try:
            require_translation_project_access(db, access_context(), resource_id, action)
        except ProjectNotFound:
            hint = session_id_hint(db, resource_id)
            if hint is None:
                raise
            raise SessionIdGivenForProject(hint) from None

    def session_id_hint(db, resource_id) -> str | None:
        # Name the mix-up only to callers who can already read that session.
        try:
            require_session_access(db, access_context(), resource_id, ProjectAction.READ)
        except (KeyError, PermissionError):
            return None
        membership = session_project_memberships(
            services.database, [resource_id], db_session=db
        ).get(resource_id)
        message = f"{resource_id} is a session id, not a translation project id."
        if membership is None:
            return f"{message} Create a translation project from this session first."
        return f"{message} Its translation project is {membership['id']}."

    def project_response(db, resource_id, *, session_resource, compact=False):
        if session_resource:
            reader = get_compact_session_project if compact else get_session_project
            result = reader(db, resource_id, paths=services.paths)
        else:
            reader = get_compact_project if compact else get_project
            result = reader(db, resource_id)
        return result if compact else enrich_project_payload(services, result, session=db)

    def mutation_response(resource_id, *, session_resource, status, replayed):
        # Readiness enrichment and access readback stay outside the writer.
        with services.database.snapshot_session() as db:
            authorize(db, resource_id, session_resource=session_resource, action=ProjectAction.READ)
            response = jsonify(project_response(db, resource_id, session_resource=session_resource))
        response.status_code = status
        if replayed:
            response.headers["Idempotency-Replayed"] = "true"
        return response

    def mutate(
        resource_id: str,
        operation_id: str,
        payload: dict,
        action,
        *,
        session_resource: bool = False,
        prepare=None,
    ):
        try:
            key = services.idempotency.validate_key(request.headers.get("Idempotency-Key"))
        except ValueError as error:
            return error_response("idempotency_key_required", str(error), 400)
        directories: list[Path] = []
        committed = False
        prepared_files = None
        try:
            early_replay = None
            if prepare is not None:
                with services.database.snapshot_session() as db:
                    authorize(
                        db,
                        resource_id,
                        session_resource=session_resource,
                        action=ProjectAction.EDIT,
                    )
                    early_replay = services.idempotency.replay_if_present(
                        db,
                        principal=principal(),
                        operation_id=operation_id,
                        idempotency_key=key,
                        payload={"resource_id": resource_id, **payload},
                    )
                    if early_replay is None:
                        prepared_files = prepare(db)
                if early_replay is not None:
                    assert early_replay.response is not None
                    return mutation_response(
                        resource_id,
                        session_resource=session_resource,
                        status=early_replay.response[1],
                        replayed=True,
                    )
                if prepared_files is not None:
                    prepared_files.materialize()
            with services.database.immediate_session() as db:
                authorize(
                    db,
                    resource_id,
                    session_resource=session_resource,
                    action=ProjectAction.EDIT,
                )
                reservation = services.idempotency.begin(
                    db,
                    principal=principal(),
                    operation_id=operation_id,
                    idempotency_key=key,
                    payload={"resource_id": resource_id, **payload},
                )
                if reservation.response is not None:
                    result, status = reservation.response
                    replayed = True
                else:
                    replayed = False
                    status = 200
                    if prepared_files is not None:
                        prepared_files.revalidate(db)
                    result = (
                        action(db, directories, prepared_files)
                        if prepare is not None
                        else action(db, directories)
                    )
                    services.idempotency.complete(
                        db,
                        reservation,
                        response=result,
                        status_code=200,
                        resource_kind="translation_project",
                        resource_id=result["project"]["id"],
                    )
            committed = True
            return mutation_response(
                resource_id,
                session_resource=session_resource,
                status=status,
                replayed=replayed,
            )
        except PermissionError:
            # PermissionError is also an OSError; preserve the common 403
            # authorization response instead of labeling it a missing file.
            raise
        except (
            KeyError,
            ValueError,
            RevisionConflict,
            IdempotencyConflict,
            IdempotencyInProgress,
            IntegrityError,
            FileNotFoundError,
            OSError,
        ) as error:
            return failure(error)
        finally:
            if prepared_files is not None:
                prepared_files.cleanup(committed=committed)
            if not committed:
                for directory in directories:
                    shutil.rmtree(directory, ignore_errors=True)

    def enqueue_project_creation(session_id: str, payload: dict):
        """Validate synchronously, then admit the forks as durable work."""

        try:
            key = services.idempotency.validate_key(request.headers.get("Idempotency-Key"))
        except ValueError as error:
            return error_response("idempotency_key_required", str(error), 400)
        request_payload = {"resource_id": session_id, **payload, "run_as_job": True}
        try:
            # Hash the pinned checkpoint and check every precondition before the
            # queue writer, so a refused request returns its usual 4xx at once.
            with services.database.snapshot_session() as db:
                authorize(
                    db,
                    session_id,
                    session_resource=True,
                    action=ProjectAction.EDIT,
                )
                early_replay = services.idempotency.replay_if_present(
                    db,
                    principal=principal(),
                    operation_id="createSessionTranslationProject",
                    idempotency_key=key,
                    payload=request_payload,
                )
                if early_replay is None:
                    validate_new_project_request(
                        db,
                        session_id,
                        payload,
                        paths=services.paths,
                        verify_file=True,
                    )
            if early_replay is not None:
                assert early_replay.response is not None
                body, status = early_replay.response
                response = jsonify(body)
                response.status_code = status
                response.headers["Idempotency-Replayed"] = "true"
                return response
            with services.database.immediate_session() as db:
                authorize(
                    db,
                    session_id,
                    session_resource=True,
                    action=ProjectAction.EDIT,
                )
                reservation = services.idempotency.begin(
                    db,
                    principal=principal(),
                    operation_id="createSessionTranslationProject",
                    idempotency_key=key,
                    payload=request_payload,
                )
                if reservation.response is not None:
                    body, status = reservation.response
                    replayed = True
                else:
                    replayed = False
                    # The checks that need no file IO repeat inside the writer,
                    # so a project or job that appeared meanwhile still refuses.
                    validate_new_project_request(
                        db,
                        session_id,
                        payload,
                        paths=services.paths,
                        verify_file=False,
                    )
                    job = services.jobs.enqueue_in_session(
                        db,
                        TRANSLATION_PROJECT_CREATE_JOB_KIND,
                        {"session_id": session_id, **payload},
                        session_id=session_id,
                        resource_keys=[f"session:{session_id}"],
                    )
                    body = job_payload(job)
                    status = 202
                    services.idempotency.complete(
                        db,
                        reservation,
                        response=body,
                        status_code=status,
                        resource_kind="job",
                        resource_id=job.id,
                    )
            response = jsonify(body)
            response.status_code = status
            if replayed:
                response.headers["Idempotency-Replayed"] = "true"
            return response
        except PermissionError:
            # PermissionError is also an OSError; preserve the common 403
            # authorization response instead of labeling it a missing file.
            raise
        except (
            KeyError,
            ValueError,
            RevisionConflict,
            TranslationProjectConflict,
            IdempotencyConflict,
            IdempotencyInProgress,
            IntegrityError,
            FileNotFoundError,
            OSError,
        ) as error:
            return failure(error)

    @app.get("/api/v1/sessions/<session_id>/translation-project")
    @require_scope("app.read")
    def session_translation_project(session_id):
        try:
            compact = compact_view()
            with services.database.snapshot_session() as db:
                authorize(db, session_id, session_resource=True, action=ProjectAction.READ)
                return jsonify(
                    project_response(db, session_id, session_resource=True, compact=compact)
                )
        except (KeyError, ValueError, RevisionConflict) as error:
            return failure(error)

    @app.post("/api/v1/sessions/<session_id>/translation-project")
    @require_scope("app.write")
    def session_translation_project_create(session_id):
        payload = parsed(TranslationProjectCreateRequest)
        if not isinstance(payload, dict):
            return payload
        if payload.pop("run_as_job", False):
            return enqueue_project_creation(session_id, payload)

        def create_now(db, directories, prepared):
            # A queued creation job would otherwise find this project and fail.
            require_no_existing_project_or_work(db, session_id)
            return create_project_in_session(
                db,
                session_id,
                **payload,
                paths=services.paths,
                session_forks=services.session_forks,
                created_directories=directories,
                prepared_files=prepared,
            )

        return mutate(
            session_id,
            "createSessionTranslationProject",
            payload,
            create_now,
            session_resource=True,
            prepare=lambda db: prepare_branch_files(
                db,
                session_id,
                payload,
                session_resource=True,
                session_forks=services.session_forks,
                paths=services.paths,
            ),
        )

    @app.get("/api/v1/translation-projects/<project_id>")
    @require_scope("app.read")
    def translation_project_get(project_id):
        try:
            compact = compact_view()
            with services.database.snapshot_session() as db:
                authorize(db, project_id, session_resource=False, action=ProjectAction.READ)
                return jsonify(
                    project_response(db, project_id, session_resource=False, compact=compact)
                )
        except (KeyError, ValueError, RevisionConflict) as error:
            return failure(error)

    @app.patch("/api/v1/translation-projects/<project_id>/settings/<section>")
    @require_scope("app.write")
    def translation_project_settings_patch(project_id, section):
        payload = parsed(TranslationProjectSettingsPatchRequest)
        if not isinstance(payload, dict):
            return payload
        try:
            key = services.idempotency.validate_key(request.headers.get("Idempotency-Key"))
        except ValueError as error:
            return error_response("idempotency_key_required", str(error), 400)
        try:
            with services.database.immediate_session() as db:
                authorize(db, project_id, session_resource=False, action=ProjectAction.EDIT)
                reservation = services.idempotency.begin(
                    db,
                    principal=principal(),
                    operation_id="patchTranslationProjectSettings",
                    idempotency_key=key,
                    payload={"project_id": project_id, "section": section, **payload},
                )
                replayed = reservation.response is not None
                if replayed:
                    result, _status = reservation.response
                else:
                    result = patch_project_settings(
                        db,
                        services.workspace_settings,
                        project_id=project_id,
                        section=section,
                        **payload,
                    )
                    services.idempotency.complete(
                        db,
                        reservation,
                        response=result,
                        status_code=200,
                        resource_kind="translation_project",
                        resource_id=project_id,
                    )
        except (
            KeyError,
            ValueError,
            RevisionConflict,
            IdempotencyConflict,
            IdempotencyInProgress,
        ) as error:
            return failure(error)
        response = jsonify(public_project_settings(result))
        if replayed:
            response.headers["Idempotency-Replayed"] = "true"
        return response

    @app.patch("/api/v1/translation-projects/<project_id>")
    @require_scope("app.write")
    def translation_project_rename(project_id):
        payload = parsed(TranslationProjectRenameRequest)
        if not isinstance(payload, dict):
            return payload
        return mutate(
            project_id,
            "renameTranslationProject",
            payload,
            lambda db, _directories: rename_project_in_session(db, project_id, **payload),
        )

    @app.post("/api/v1/translation-projects/<project_id>/branches")
    @require_scope("app.write")
    def translation_project_branches_create(project_id):
        payload = parsed(TranslationBranchesCreateRequest)
        if not isinstance(payload, dict):
            return payload
        return mutate(
            project_id,
            "createTranslationProjectBranches",
            payload,
            lambda db, directories, prepared: create_branches_in_session(
                db,
                project_id,
                **payload,
                session_forks=services.session_forks,
                paths=services.paths,
                created_directories=directories,
                prepared_files=prepared,
            ),
            prepare=lambda db: prepare_branch_files(
                db,
                project_id,
                payload,
                session_resource=False,
                session_forks=services.session_forks,
                paths=services.paths,
            ),
        )

    @app.get("/api/v1/translation-branches/<branch_id>/passages")
    @require_scope("app.read")
    def translation_branch_passages_get(branch_id):
        try:
            offset, limit = branch_page_params(200)
            with services.database.snapshot_session() as db:
                authorize_branch(db, branch_id, ProjectAction.READ)
                branch, project = resolve_branch(db, branch_id)
                return jsonify(
                    read_passages(
                        db,
                        branch,
                        project,
                        artifact_id=request.args.get("artifact_id") or None,
                        offset=offset,
                        limit=limit,
                    )
                )
        except AccessDenied:
            return error_response("forbidden", "The requested action is not permitted.", 403)
        except NoSelectedTranslation:
            return error_response("not_found", "The branch has no selected translation.", 404)
        except (KeyError, ValueError) as error:
            return failure(error)

    @app.get("/api/v1/translation-branches/<branch_id>/revisions")
    @require_scope("app.read")
    def translation_branch_revisions_get(branch_id):
        try:
            offset, limit = branch_page_params(50)
            with services.database.snapshot_session() as db:
                authorize_branch(db, branch_id, ProjectAction.READ)
                branch, _project = resolve_branch(db, branch_id)
                return jsonify(list_revisions(db, branch, offset=offset, limit=limit))
        except AccessDenied:
            return error_response("forbidden", "The requested action is not permitted.", 403)
        except (KeyError, ValueError) as error:
            return failure(error)

    @app.get("/api/v1/translation-branches/<branch_id>/holds")
    @require_scope("app.read")
    def translation_branch_holds_get(branch_id):
        include = str(request.args.get("include") or "")
        if include not in {"", "live", "all"}:
            return error_response("validation_error", "include must be live or all.", 422)
        try:
            with services.database.snapshot_session() as db:
                authorize_branch(db, branch_id, ProjectAction.READ)
                resolve_branch(db, branch_id)
                return jsonify(
                    {"holds": holds_for_branch(db, branch_id, include_all=include == "all")}
                )
        except AccessDenied:
            return error_response("forbidden", "The requested action is not permitted.", 403)
        except (KeyError, ValueError) as error:
            return failure(error)

    @app.post("/api/v1/translation-branches/<branch_id>/holds")
    @require_scope("app.write")
    def translation_branch_hold_create(branch_id):
        payload = parsed(BranchHoldCreateRequest)
        if not isinstance(payload, dict):
            return payload
        acting = principal()
        if acting is None:
            return error_response("forbidden", "The requested action is not permitted.", 403)
        expires_at = payload["expires_at"]
        normalized_expiry = normalize_expiry(expires_at)
        digest_payload = {
            "branch_id": branch_id,
            "holder": payload["holder"],
            "ref": payload["ref"],
            "label": payload["label"],
            "expires_at": (
                normalized_expiry.isoformat() if normalized_expiry is not None else None
            ),
        }
        try:
            request_key = str(payload["request_key"])
            with services.database.immediate_session() as db:
                branch, _access = authorize_branch_with_access(db, branch_id, ProjectAction.EDIT)
                existing_hold = db.scalar(
                    select(TranslationBranchHold).where(
                        TranslationBranchHold.branch_id == branch_id,
                        TranslationBranchHold.request_key == request_key,
                    )
                )
                if existing_hold is not None:
                    matches = (
                        existing_hold.holder == payload["holder"]
                        and existing_hold.ref == payload["ref"]
                        and existing_hold.label == payload["label"]
                        and normalize_expiry(existing_hold.expires_at) == normalized_expiry
                    )
                    if not matches:
                        raise IdempotencyConflict(
                            "This request_key was used with a different hold request."
                        )
                    body = {"hold": hold_payload(existing_hold)}
                    status = 201
                    replayed = True
                else:
                    reservation = services.idempotency.begin(
                        db,
                        principal=acting,
                        operation_id="createTranslationBranchHold",
                        idempotency_key=request_key,
                        payload=digest_payload,
                    )
                    if reservation.response is not None:
                        body, status = reservation.response
                        replayed = True
                    else:
                        replayed = False
                        hold = create_hold(
                            db,
                            branch_id,
                            holder=payload["holder"],
                            ref=payload["ref"],
                            label=payload["label"],
                            expires_at=normalized_expiry,
                            attribution=attribution_from_principal(acting),
                            request_key=request_key,
                        )
                        body = {"hold": hold_payload(hold)}
                        status = 201
                        services.idempotency.complete(
                            db,
                            reservation,
                            response=body,
                            status_code=status,
                            resource_kind="translation_branch_hold",
                            resource_id=hold.id,
                        )
                body = {
                    **body,
                    "open_work": open_work_for_session(db, branch.session_id),
                }
            response = jsonify(body)
            response.status_code = status
            if replayed:
                response.headers["Idempotency-Replayed"] = "true"
            return response
        except ReviewHoldLimit as error:
            return error_response("too_many_holds", str(error), 409)
        except IdempotencyConflict as error:
            return error_response(
                "idempotency_key_conflict", str(error), 409, {"retryable": error.retryable}
            )
        except IdempotencyInProgress as error:
            return error_response(error.code, str(error), 409, {"retryable": error.retryable})
        except AccessDenied:
            return error_response("forbidden", "The requested action is not permitted.", 403)
        except (KeyError, ValueError) as error:
            return failure(error)

    @app.post("/api/v1/translation-branches/<branch_id>/holds/<hold_id>/release")
    @require_scope("app.write")
    def translation_branch_hold_release(branch_id, hold_id):
        payload = parsed(BranchHoldReleaseRequest)
        if not isinstance(payload, dict):
            return payload
        acting = principal()
        if acting is None:
            return error_response("forbidden", "The requested action is not permitted.", 403)
        try:
            with services.database.immediate_session() as db:
                _branch, access = authorize_branch_with_access(db, branch_id, ProjectAction.EDIT)
                hold = db.get(TranslationBranchHold, hold_id)
                if hold is None or hold.branch_id != branch_id:
                    raise KeyError(hold_id)
                creator = (hold.attribution_json or {}).get("actor") or {}
                holder_user = creator.get("user_id") if isinstance(creator, dict) else None
                is_holder = bool(holder_user) and holder_user == (acting.user_id or acting.subject)
                is_owner = access.workspace_role in {"owner", "admin"}
                if not (is_holder or is_owner):
                    raise AccessDenied()
                hold = release_hold(
                    db,
                    hold,
                    expected_revision=payload["expected_revision"],
                    note=payload["note"],
                    attribution=attribution_from_principal(acting, note=payload["note"]),
                )
                body = {"hold": hold_payload(hold)}
            return jsonify(body)
        except HoldRevisionConflict as error:
            return error_response("revision_conflict", str(error), 409)
        except AccessDenied:
            return error_response("forbidden", "The requested action is not permitted.", 403)
        except (KeyError, ValueError) as error:
            return failure(error)

    @app.get("/api/v1/translation-branches/<branch_id>/outputs")
    @require_scope("app.read")
    def translation_branch_outputs_get(branch_id):
        kind = str(request.args.get("kind") or "")
        if kind not in OUTPUT_KINDS:
            return error_response(
                "validation_error",
                "kind must be one of dub_audio, dub_video or subtitles.",
                422,
            )
        try:
            with services.database.snapshot_session() as db:
                authorize_branch(db, branch_id, ProjectAction.READ)
                branch, _project = resolve_branch(db, branch_id)
                return jsonify(list_branch_outputs(db, branch, kind=kind))
        except AccessDenied:
            return error_response("forbidden", "The requested action is not permitted.", 403)
        except (KeyError, ValueError) as error:
            return failure(error)

    @app.post("/api/v1/translation-branches/<branch_id>/passages")
    @require_scope("app.write")
    def translation_branch_passages_post(branch_id):
        payload = parsed(BranchPassagesWriteRequest)
        if not isinstance(payload, dict):
            return payload
        try:
            services.idempotency.validate_key(request.headers.get("Idempotency-Key"))
        except ValueError as error:
            return error_response("idempotency_key_required", str(error), 400)
        acting = principal()
        if acting is None:
            return error_response("forbidden", "The requested action is not permitted.", 403)

        def authorize_write(db, action):
            authorize_branch(db, branch_id, action)

        writer = BranchPassageWriter(services)
        try:
            body, status, replayed = writer.write(
                principal=acting,
                branch_id=branch_id,
                body=payload,
                idempotency_key=request.headers.get("Idempotency-Key"),
                authorize=authorize_write,
            )
        except PassageInvalid as error:
            return error_response("passage_invalid", str(error), 422, {"passages": error.passages})
        except HeadMoved as error:
            return error_response(
                "head_moved",
                str(error),
                409,
                {"head": error.head, "conflicts": error.conflicts},
            )
        except ReviewHoldLimit as error:
            return error_response("too_many_holds", str(error), 409)
        except IdempotencyConflict as error:
            return error_response(
                "idempotency_key_conflict", str(error), 409, {"retryable": error.retryable}
            )
        except IdempotencyInProgress as error:
            return error_response(error.code, str(error), 409, {"retryable": error.retryable})
        except AccessDenied:
            return error_response("forbidden", "The requested action is not permitted.", 403)
        except RuntimeError as error:
            return error_response("revision_conflict", str(error), 409)
        except (KeyError, ValueError) as error:
            return failure(error)
        response = jsonify(body)
        response.status_code = status
        if replayed:
            response.headers["Idempotency-Replayed"] = "true"
        return response

    @app.post("/api/v1/translation-projects/<project_id>/source")
    @require_scope("app.write")
    def translation_project_source_update(project_id):
        payload = parsed(TranslationProjectSourceUpdateRequest)
        if not isinstance(payload, dict):
            return payload
        return mutate(
            project_id,
            "updateTranslationProjectSource",
            payload,
            lambda db, _directories: update_project_source_in_session(
                db,
                project_id,
                **payload,
                paths=services.paths,
            ),
        )
