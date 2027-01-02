"""Small deterministic OpenAPI document for frontend client generation."""

from __future__ import annotations

import re

from .accounts.account_openapi import ACCOUNT_SCHEMAS, account_paths
from .accounts.assistant_openapi import ASSISTANT_SCHEMAS, assistant_paths
from .accounts.workspace_openapi import WORKSPACE_SCHEMAS, workspace_paths
from .artifacts.project_space_routes import PROJECT_SPACE_SCHEMAS, project_space_paths
from .cast.generation_control_openapi import (
    GENERATION_CONTROL_SCHEMAS,
    generation_control_paths,
)
from .dispatch.assistant_work_schemas import AssistantWorkResponse
from .dispatch.dispatch_schemas import DISPATCH_SCHEMA_MODELS
from .exports.comparison_export_openapi import COMPARISON_EXPORT_SCHEMAS, comparison_export_paths
from .exports.export_audio_openapi import export_audio_paths
from .generation.audiobook_openapi import AUDIOBOOK_SCHEMAS, VOICE_SETUP_SCHEMAS, audiobook_paths
from .generation.generation_recast_openapi import GENERATION_RECAST_SCHEMAS, generation_recast_paths
from .generation.generation_review import PROJECTABLE_SEGMENT_FIELDS
from .generation.generation_summary import GenerationSummary
from .http.schemas import SCHEMA_MODELS
from .identity import ApplicationIdentityDocument
from .jobs.work import EventBounds, WorkError, WorkEvent, WorkEventPage, WorkView
from .languages.project_export_bundle_routes import (
    PROJECT_EXPORT_BUNDLE_SCHEMAS,
    project_export_bundle_paths,
)
from .languages.project_operation_routes import PROJECT_OPERATION_SCHEMAS, project_operation_paths
from .languages.translation_project_routes import PROJECT_SCHEMAS, translation_project_paths
from .library.library_routes import LIBRARY_SCHEMAS, library_paths
from .openapi_parameters import state_parameters
from .openapi_scopes import state_scopes
from .plans.performance_openapi import PERFORMANCE_SCHEMAS, performance_paths
from .plans.speech_selection_openapi import SPEECH_SELECTION_SCHEMAS, speech_selection_paths
from .project_copy.project_copy_openapi import PROJECT_COPY_SCHEMAS, project_copy_paths
from .projects.project_folder_routes import PROJECT_FOLDER_SCHEMAS, project_folder_paths
from .projects.project_sharing_openapi import PROJECT_SHARING_SCHEMAS, project_sharing_paths
from .providers.readiness_schemas import READINESS_SCHEMAS, extend_readiness_paths
from .providers.speech_catalogue_openapi import extend_speech_catalogue_paths
from .public_links.public_link_openapi import PUBLIC_LINK_SCHEMAS, public_link_paths
from .repair.repair_batch_openapi import repair_batch_paths
from .repair.repair_batch_schemas import RepairBatchUndoRequest
from .sessions.session_purge_job_openapi import SESSION_PURGE_JOB_SCHEMAS, session_purge_job_paths
from .sessions.session_purge_openapi import SESSION_PURGE_SCHEMAS, session_purge_paths
from .settings.library_file_routes import LIBRARY_FILE_SCHEMAS, library_file_paths
from .sounds.sound_openapi import SOUND_SCHEMAS, sound_paths
from .transcription.quick_transcription_openapi import transcription_paths
from .transcription.quick_transcription_schemas import (
    TranscriptionCreate,
    TranscriptionResultPage,
    TranscriptionSnapshot,
    TranscriptionWait,
)
from .voices.google_voice_design_schemas import GoogleVoiceDesignCreate
from .voices.voice_catalog_openapi import (
    VOICE_CATALOG_SCHEMAS,
    extend_voice_lifecycle_paths,
    voice_catalog_paths,
)
from .workflow.running_work_routes import RUNNING_WORK_SCHEMAS, running_work_paths
from .workflow.session_flow_routes import FLOW_SCHEMAS, session_flow_paths
from .workflow.workflow_improvements_openapi import (
    WORKFLOW_IMPROVEMENT_SCHEMAS,
    workflow_improvements_paths,
)


def build_openapi_document() -> dict:
    schemas: dict[str, dict] = dict(SESSION_PURGE_SCHEMAS)
    contract_models = {
        **PUBLIC_LINK_SCHEMAS,
        **LIBRARY_FILE_SCHEMAS,
        **LIBRARY_SCHEMAS,
        **RUNNING_WORK_SCHEMAS,
        **PROJECT_SPACE_SCHEMAS,
        **ACCOUNT_SCHEMAS,
        **ASSISTANT_SCHEMAS,
        **WORKSPACE_SCHEMAS,
        **SCHEMA_MODELS,
        **DISPATCH_SCHEMA_MODELS,
        **WORKFLOW_IMPROVEMENT_SCHEMAS,
        **FLOW_SCHEMAS,
        **PROJECT_SCHEMAS,
        **PROJECT_FOLDER_SCHEMAS,
        **PROJECT_SHARING_SCHEMAS,
        **PROJECT_COPY_SCHEMAS,
        **PROJECT_OPERATION_SCHEMAS,
        **PROJECT_EXPORT_BUNDLE_SCHEMAS,
        **COMPARISON_EXPORT_SCHEMAS,
        **SESSION_PURGE_JOB_SCHEMAS,
        **PERFORMANCE_SCHEMAS,
        **GENERATION_CONTROL_SCHEMAS,
        **GENERATION_RECAST_SCHEMAS,
        "GenerationSummary": GenerationSummary,
        "GoogleVoiceDesignCreate": GoogleVoiceDesignCreate,
        **AUDIOBOOK_SCHEMAS,
        **VOICE_SETUP_SCHEMAS,
        **READINESS_SCHEMAS,
        **SPEECH_SELECTION_SCHEMAS,
        **SOUND_SCHEMAS,
        **VOICE_CATALOG_SCHEMAS,
        "ApplicationIdentityDocument": ApplicationIdentityDocument,
        "RepairBatchUndoRequest": RepairBatchUndoRequest,
        "EventBounds": EventBounds,
        "WorkError": WorkError,
        "WorkEvent": WorkEvent,
        "WorkEventPage": WorkEventPage,
        "WorkView": WorkView,
        "TranscriptionCreate": TranscriptionCreate,
        "TranscriptionWait": TranscriptionWait,
        "TranscriptionSnapshot": TranscriptionSnapshot,
        "TranscriptionResultPage": TranscriptionResultPage,
    }
    contract_models["AssistantWorkResponse"] = AssistantWorkResponse
    for name, model in contract_models.items():
        schema = model.model_json_schema(ref_template="#/components/schemas/{model}")
        definitions = schema.pop("$defs", {})
        for definition_name, definition in definitions.items():
            existing = schemas.get(definition_name)
            if existing is not None and existing != definition:
                raise ValueError(f"Conflicting OpenAPI schema definition: {definition_name}")
            schemas[definition_name] = definition
        schemas[name] = schema
    schemas["XttsModel"] = {
        "type": "object",
        "required": [
            "id",
            "object",
            "owned_by",
            "is_default",
            "is_local",
            "removable",
            "source",
            "bundle_complete",
            "lifecycle_supported",
        ],
        "properties": {
            "id": {"type": "string"},
            "object": {"type": "string"},
            "created": {"type": "integer", "minimum": 0},
            "owned_by": {"type": "string"},
            "is_default": {"type": "boolean"},
            "is_local": {"type": "boolean"},
            "removable": {"type": "boolean"},
            "source": {"type": "string"},
            "relative_path": {"type": ["string", "null"]},
            "bundle_complete": {"type": "boolean"},
            "lifecycle_supported": {"type": "boolean"},
        },
    }
    schemas["ParameterDefinition"] = {
        "type": "object",
        "required": [
            "section",
            "name",
            "label",
            "description",
            "default",
            "value_type",
        ],
        "properties": {
            "section": {"type": "string"},
            "name": {"type": "string"},
            "label": {"type": "string"},
            "description": {"type": "string"},
            "default": {},
            "value_type": {
                "type": "string",
                "enum": [
                    "boolean",
                    "integer",
                    "number",
                    "string",
                    "object",
                    "array",
                ],
            },
            "unit": {"type": "string"},
            "minimum": {"type": "number"},
            "maximum": {"type": "number"},
            "choices": {"type": "array", "items": {}},
            "applicability": {"type": "string"},
            "caveat": {"type": "string"},
        },
    }
    schemas["ParameterDefinitionsResponse"] = {
        "type": "object",
        "required": [
            "schema_version",
            "items",
            "matched_count",
            "returned_count",
            "truncated",
            "available_sections",
        ],
        "properties": {
            "schema_version": {"type": "integer", "const": 1, "default": 1},
            "items": {
                "type": "array",
                "items": {"$ref": "#/components/schemas/ParameterDefinition"},
            },
            "matched_count": {"type": "integer", "minimum": 0},
            "returned_count": {"type": "integer", "minimum": 0},
            "truncated": {"type": "boolean"},
            "available_sections": {
                "type": "array",
                "items": {"type": "string"},
            },
        },
    }
    schemas["GenerationAdmissionReceipt"] = {
        "type": "object",
        "required": [
            "id",
            "job_id",
            "session_id",
            "status",
            "stage",
            "speech_plan_revision_id",
            "request_id",
            "cancellable",
            "poll_after_ms",
        ],
        "properties": {
            **{
                key: {"type": "string"}
                for key in ("id", "job_id", "session_id", "speech_plan_revision_id", "request_id")
            },
            "status": {"type": "string", "const": "queued"},
            "stage": {"type": "string", "const": "preparing"},
            "cancellable": {"type": "boolean"},
            "poll_after_ms": {"type": "integer", "minimum": 0},
        },
    }
    schemas["GenerationTimingRepairRequest"] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "preview": {
                "type": "boolean",
                "default": False,
                "description": (
                    "When true, queue a CPU-only `generation.repair-preview` job "
                    "that lists the candidates, thresholds and synthesis calls a "
                    "repair would make, without synthesising audio or changing "
                    "the plan. Poll the returned job."
                ),
            },
        },
    }
    schemas["GenerationTimingRepairReceipt"] = {
        "type": "object",
        "required": ["job_id", "generation_run_id", "session_id", "status", "reused_job"],
        "properties": {
            "job_id": {
                "type": "string",
                "description": "Durable generation.repair-existing job identifier.",
            },
            "generation_run_id": {
                "type": "string",
                "description": "Run the repair was requested for. A continuation may be requested on the pass's root or on the child it accepted; its job names the root either way.",
            },
            "session_id": {"type": "string"},
            "status": {
                "type": "string",
                "enum": ["queued", "running", "succeeded"],
                "description": (
                    "Job status captured when this receipt was created. The "
                    "receipt is a frozen snapshot, not live progress: an "
                    "Idempotency-Key replay returns the retained value even "
                    "after the job finished. Re-read the generation run or job "
                    "resource for current state."
                ),
            },
            "reused_job": {
                "type": "boolean",
                "description": "True when an eligible existing job was returned instead of queueing a new pass.",
            },
        },
    }
    document = {
        "openapi": "3.1.0",
        "info": {"title": "Pandrator API", "version": "1.0.0"},
        "servers": [{"url": "/"}],
        "paths": {
            "/api/v1/health": {
                "get": {
                    "operationId": "getHealth",
                    "responses": {"200": {"description": "Healthy"}},
                }
            },
            "/api/v1/system/identity": {
                "get": {
                    "operationId": "getSystemIdentity",
                    "responses": {
                        "200": {
                            "description": "Stable authenticated application identity",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "$ref": "#/components/schemas/ApplicationIdentityDocument"
                                    }
                                }
                            },
                        }
                    },
                }
            },
            "/api/v1/parameter-definitions": {
                "get": {
                    "operationId": "getParameterDefinitions",
                    "parameters": [
                        {
                            "name": "section",
                            "in": "query",
                            "required": False,
                            "style": "form",
                            "explode": True,
                            "schema": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                        },
                        {
                            "name": "name",
                            "in": "query",
                            "required": False,
                            "style": "form",
                            "explode": True,
                            "schema": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                        },
                        {
                            "name": "workflow_kind",
                            "in": "query",
                            "required": False,
                            "schema": {
                                "type": "string",
                                "enum": [
                                    "audiobook",
                                    "subtitles",
                                    "voiceover",
                                    "media_edit",
                                ],
                            },
                        },
                        {
                            "name": "query",
                            "in": "query",
                            "required": False,
                            "schema": {"type": "string"},
                        },
                        {
                            "name": "limit",
                            "in": "query",
                            "required": False,
                            "schema": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 300,
                                "default": 100,
                            },
                        },
                    ],
                    "responses": {
                        "200": {
                            "description": "Filtered parameter definitions",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "$ref": "#/components/schemas/ParameterDefinitionsResponse"
                                    }
                                }
                            },
                        },
                        "422": {"description": "Invalid parameter filters"},
                    },
                }
            },
            "/api/v1/capabilities": {
                "get": {
                    "operationId": "getCapabilities",
                    "responses": {"200": {"description": "Runtime capabilities"}},
                }
            },
            "/api/v1/sessions": {
                "get": {
                    "operationId": "listSessions",
                    "responses": {"200": {"description": "Sessions"}},
                },
                "post": {
                    "operationId": "createSession",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/SessionCreate"}
                            }
                        },
                    },
                    "responses": {"201": {"description": "Created"}},
                },
            },
            "/api/v1/sessions/{sessionId}": {
                "get": {
                    "operationId": "getSession",
                    "parameters": [
                        {
                            "name": "sessionId",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string", "format": "uuid"},
                        }
                    ],
                    "responses": {"200": {"description": "Session"}},
                },
                "patch": {
                    "operationId": "updateSession",
                    "parameters": [
                        {
                            "name": "sessionId",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string", "format": "uuid"},
                        },
                        {
                            "name": "If-Match",
                            "in": "header",
                            "required": True,
                            "schema": {"type": "string"},
                        },
                    ],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/SessionUpdate"}
                            }
                        },
                    },
                    "responses": {
                        "200": {"description": "Updated"},
                        "409": {"description": "Revision conflict"},
                    },
                },
                "delete": {
                    "operationId": "trashSession",
                    "parameters": [
                        {
                            "name": "sessionId",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string", "format": "uuid"},
                        },
                        {
                            "name": "If-Match",
                            "in": "header",
                            "required": True,
                            "schema": {"type": "string"},
                        },
                    ],
                    "responses": {
                        "200": {"description": "Session moved to trash"},
                        "409": {"description": "Revision conflict"},
                    },
                },
            },
            "/api/v1/sessions/{sessionId}/media-edit": {
                "get": {
                    "operationId": "getMediaEdit",
                    "parameters": [
                        {
                            "name": "sessionId",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string", "format": "uuid"},
                        }
                    ],
                    "responses": {"200": {"description": "Media-edit state"}},
                },
                "put": {
                    "operationId": "updateMediaEdit",
                    "parameters": [
                        {
                            "name": "sessionId",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string", "format": "uuid"},
                        },
                        {
                            "name": "If-Match",
                            "in": "header",
                            "required": True,
                            "schema": {"type": "string"},
                        },
                    ],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/MediaEditUpdateRequest"}
                            }
                        },
                    },
                    "responses": {
                        "200": {"description": "Updated media-edit revision"},
                        "409": {"description": "Revision conflict"},
                        "428": {"description": "Revision precondition required"},
                    },
                },
            },
            "/api/v1/sessions/{sessionId}/media-edit/prepare": {
                "post": {
                    "operationId": "prepareMediaEdit",
                    "parameters": [
                        {
                            "name": "sessionId",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string", "format": "uuid"},
                        }
                    ],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/MediaEditPrepareRequest"}
                            }
                        },
                    },
                    "responses": {
                        "200": {"description": "Existing media-edit revision"},
                        "201": {"description": "Prepared media-edit revision"},
                    },
                }
            },
            "/api/v1/sessions/{sessionId}/media-edit/cuts": {
                "get": {
                    "operationId": "listMediaEditCuts",
                    "parameters": [
                        {
                            "name": "sessionId",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string", "format": "uuid"},
                        },
                        {
                            "name": "revision",
                            "in": "query",
                            "required": False,
                            "schema": {"type": "integer", "minimum": 1},
                        },
                        {
                            "name": "cut_index",
                            "in": "query",
                            "required": False,
                            "schema": {"type": "integer", "minimum": 1},
                        },
                        {
                            "name": "edge",
                            "in": "query",
                            "required": False,
                            "schema": {"type": "string", "enum": ["start", "end"]},
                        },
                        {
                            "name": "context_ms",
                            "in": "query",
                            "required": False,
                            "schema": {
                                "type": "integer",
                                "minimum": 250,
                                "maximum": 30000,
                                "default": 5000,
                            },
                        },
                        {
                            "name": "cue_limit",
                            "in": "query",
                            "required": False,
                            "schema": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 100,
                                "default": 40,
                            },
                        },
                    ],
                    "responses": {
                        "200": {"description": "Bounded media-edit cuts or boundary evidence"},
                        "422": {"description": "Invalid cut or boundary query"},
                    },
                }
            },
            "/api/v1/sessions/{sessionId}/media-edit/boundary": {
                "patch": {
                    "operationId": "refineMediaEditBoundary",
                    "parameters": [
                        {
                            "name": "sessionId",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string", "format": "uuid"},
                        },
                        {
                            "name": "If-Match",
                            "in": "header",
                            "required": True,
                            "schema": {"type": "string"},
                        },
                    ],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/MediaEditBoundaryRequest"}
                            }
                        },
                    },
                    "responses": {
                        "200": {"description": "Boundary refinement result"},
                        "409": {"description": "Revision conflict"},
                        "422": {"description": "Invalid boundary refinement"},
                        "428": {"description": "Revision precondition required"},
                    },
                }
            },
            "/api/v1/sessions/{sessionId}/media-edit/propose": {
                "post": {
                    "operationId": "proposeMediaEdit",
                    "parameters": [
                        {
                            "name": "sessionId",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string", "format": "uuid"},
                        }
                    ],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/MediaEditProposeRequest"}
                            }
                        },
                    },
                    "responses": {"202": {"description": "Proposal job queued"}},
                }
            },
            "/api/v1/sessions/{sessionId}/media-edit/render": {
                "post": {
                    "operationId": "renderMediaEdit",
                    "parameters": [
                        {
                            "name": "sessionId",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string", "format": "uuid"},
                        }
                    ],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/MediaEditRenderRequest"}
                            }
                        },
                    },
                    "responses": {"202": {"description": "Render job queued"}},
                }
            },
            "/api/v1/sessions/{sessionId}/forks": {
                "post": {
                    "operationId": "forkSession",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/SessionForkRequest"}
                            }
                        },
                    },
                    "responses": {
                        "201": {"description": "Independent session fork created"},
                        "422": {"description": "Unsupported checkpoint"},
                    },
                }
            },
            "/api/v1/jobs": {
                "get": {
                    "operationId": "listJobs",
                    "parameters": [
                        {"name": "session_id", "in": "query", "schema": {"type": "string"}},
                        {"name": "kind", "in": "query", "schema": {"type": "string"}},
                        {
                            "name": "limit",
                            "in": "query",
                            "schema": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 500,
                                "default": 100,
                            },
                        },
                        {
                            "name": "cursor",
                            "in": "query",
                            "schema": {"type": "string"},
                            "description": "The next_cursor of the page before; older jobs follow it.",
                        },
                        {
                            "name": "view",
                            "in": "query",
                            "schema": {
                                "type": "string",
                                "enum": ["full", "compact"],
                                "default": "full",
                            },
                            "description": "Compact keeps job status and errors; full includes job inputs and results.",
                        },
                    ],
                    "responses": {
                        "200": {"description": "Jobs"},
                        "422": {"description": "Unknown view or cursor"},
                    },
                },
                "post": {
                    "operationId": "createJob",
                    "description": (
                        "Submit an approved command: noop accepts duration (0-30 seconds) and echo; "
                        "session.bundle.export accepts session_id and include_sources. "
                        "The envelope and payload session IDs must agree. Other worker kinds use "
                        "their workflow, generation, voice, sound or model endpoints. "
                        "Current resource authority is required in addition to Administrator scope."
                    ),
                    "x-required-scopes": ["app.admin", "app.run"],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "allOf": [
                                        {"$ref": "#/components/schemas/JobCreate"},
                                        {
                                            "properties": {
                                                "kind": {
                                                    "type": "string",
                                                    "enum": ["noop", "session.bundle.export"],
                                                }
                                            }
                                        },
                                    ]
                                }
                            }
                        },
                    },
                    "responses": {
                        "202": {"description": "Approved command queued"},
                        "403": {
                            "description": "Current role, scope or resource authority required"
                        },
                        "404": {"description": "Session or receipt job unavailable"},
                        "409": {"description": "Command state or idempotency conflict"},
                        "422": {
                            "description": "Invalid command fields or job_operation_required; use the domain endpoint"
                        },
                    },
                },
            },
            "/api/v1/work": {
                "get": {
                    "operationId": "listWork",
                    "responses": {"200": {"description": "Payload-free durable work projections"}},
                }
            },
            "/api/v1/requests/{idempotencyKey}": {
                "get": {
                    "operationId": "getRequestOutcome",
                    "description": (
                        "Says only whether one of the caller's keyed requests is "
                        "running, completed or unknown. To get the answer of a "
                        "completed request, send the same request with the same "
                        "Idempotency-Key again: current access and the payload are "
                        "checked before the stored answer is returned."
                    ),
                    "parameters": [
                        {
                            "name": "idempotencyKey",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string", "minLength": 8, "maxLength": 200},
                        },
                    ],
                    "responses": {
                        "200": {
                            "description": "What became of one of the caller's keyed requests",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "required": ["key", "state", "created_at", "expires_at"],
                                        "properties": {
                                            "key": {"type": "string"},
                                            "state": {
                                                "type": "string",
                                                "enum": ["running", "completed", "unknown"],
                                            },
                                            "created_at": {
                                                "type": ["string", "null"],
                                                "format": "date-time",
                                            },
                                            "expires_at": {
                                                "type": ["string", "null"],
                                                "format": "date-time",
                                            },
                                        },
                                    }
                                }
                            },
                        }
                    },
                }
            },
            "/api/v1/work/{jobId}": {
                "get": {
                    "operationId": "getWork",
                    "responses": {
                        "200": {
                            "description": "Payload-free durable work projection",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/WorkView"}
                                }
                            },
                        }
                    },
                }
            },
            "/api/v1/work/{jobId}/events": {
                "get": {
                    "operationId": "listWorkEvents",
                    "responses": {
                        "200": {
                            "description": "Bounded redacted work events",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/WorkEventPage"}
                                }
                            },
                        }
                    },
                }
            },
            "/api/v1/work/{jobId}/cancel": {
                "post": {
                    "operationId": "cancelWork",
                    "parameters": [
                        {
                            "name": "Idempotency-Key",
                            "in": "header",
                            "required": True,
                            "schema": {
                                "type": "string",
                                "minLength": 8,
                                "maxLength": 200,
                            },
                        }
                    ],
                    "responses": {
                        "200": {
                            "description": "Cancellation requested",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/WorkView"}
                                }
                            },
                        }
                    },
                }
            },
            "/api/v1/events": {
                "get": {
                    "operationId": "streamEvents",
                    "responses": {"200": {"description": "New job events and changes, as SSE"}},
                }
            },
            "/api/v1/events/snapshot": {
                "get": {
                    "operationId": "getEventSnapshot",
                    "parameters": [
                        {
                            "name": "view",
                            "in": "query",
                            "required": False,
                            "schema": {
                                "type": "string",
                                "enum": ["full", "compact"],
                                "default": "full",
                            },
                            "description": "Compact keeps job status and errors; full includes job inputs and results.",
                        }
                    ],
                    "responses": {
                        "200": {"description": "Initial event-stream resource snapshot and cursor"}
                    },
                }
            },
            "/api/v1/auth/status": {
                "get": {
                    "operationId": "getAuthStatus",
                    "responses": {
                        "200": {
                            "description": "Authentication status and current account role",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/AuthStatusResponse"}
                                }
                            },
                        }
                    },
                }
            },
            "/api/v1/auth/bootstrap": {
                "post": {
                    "operationId": "exchangeBootstrapToken",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/BootstrapRequest"}
                            }
                        },
                    },
                    "responses": {"200": {"description": "Authenticated"}},
                }
            },
            "/api/v1/auth/manager-browser-bootstrap": {
                "post": {
                    "operationId": "createManagerBrowserBootstrapGrant",
                    "responses": {
                        "200": {"description": "Full-authority one-use browser bootstrap grant"}
                    },
                }
            },
            "/api/v1/auth/manager-bootstrap": {
                "post": {
                    "operationId": "createManagerBootstrapGrant",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/ManagerBootstrapRequest"}
                            }
                        },
                    },
                    "responses": {
                        "200": {"description": "Scoped one-use automation bootstrap grant"}
                    },
                }
            },
            "/api/v1/auth/login": {
                "post": {
                    "operationId": "login",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/LoginRequest"}
                            }
                        },
                    },
                    "responses": {"200": {"description": "Authenticated"}},
                }
            },
            "/api/v1/auth/password": {
                "post": {
                    "operationId": "changePassword",
                    "description": "Change your own password, from a signed-in browser session only. The present password is checked under the sign-in limits. Every other browser session ends; this one is replaced, with a new CSRF value. Assistants, tokens and project links you made stay unless withdraw_access is true; a guest may have to open a link again. Queued and running work stops being authorised: while there is any, the change is refused (work_under_way, with details.jobs) unless stop_work is true.",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/PasswordChangeRequest"}
                            }
                        },
                    },
                    "responses": {
                        "200": {
                            "description": "Password saved and signed in again",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "$ref": "#/components/schemas/PasswordChangeResponse"
                                    }
                                }
                            },
                        },
                        "400": {"description": "The new password is not acceptable"},
                        "403": {"description": "Wrong present password, or not a browser session"},
                        "409": {
                            "description": "Work is under way, no password is set, or the account changed"
                        },
                        "422": {"description": "Invalid input; sensitive values omitted"},
                        "429": {"description": "Too many failed attempts"},
                    },
                }
            },
            "/api/v1/auth/logout": {
                "post": {
                    "operationId": "logout",
                    "responses": {"204": {"description": "Signed out"}},
                }
            },
            "/api/v1/auth/tokens": {
                "get": {
                    "operationId": "listApiTokens",
                    "responses": {
                        "200": {
                            "description": "Tokens",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/ApiTokenListResponse"}
                                }
                            },
                        }
                    },
                },
                "post": {
                    "operationId": "createApiToken",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/TokenCreateRequest"}
                            }
                        },
                    },
                    "responses": {"201": {"description": "Created"}},
                },
            },
            "/api/v1/auth/tokens/{tokenId}": {
                "delete": {
                    "operationId": "revokeApiToken",
                    "description": "Revoke a token owned by the current account.",
                    "responses": {
                        "204": {"description": "Revoked"},
                        "404": {"description": "Token not found"},
                    },
                }
            },
            "/api/v1/auth/automation/authorize": {
                "get": {
                    "operationId": "authorizeAutomationClient",
                    "description": "Account consent with explicit workspace resources, exact redirect matching and mandatory S256 PKCE.",
                    "responses": {
                        "200": {"description": "Consent page"},
                        "302": {"description": "Authorization response"},
                    },
                }
            },
            "/api/v1/auth/automation/token": {
                "post": {
                    "operationId": "exchangeAutomationCode",
                    "responses": {"200": {"description": "Bound automation credential"}},
                }
            },
            "/api/v1/auth/automation-clients": {
                "get": {
                    "operationId": "listAutomationClients",
                    "responses": {
                        "200": {
                            "description": "Automation clients",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "$ref": "#/components/schemas/AutomationClientListResponse"
                                    }
                                }
                            },
                        }
                    },
                },
                "post": {
                    "operationId": "registerAutomationClient",
                    "x-required-scopes": ["app.admin", "app.credentials.write"],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "$ref": "#/components/schemas/AutomationClientCreateRequest"
                                }
                            }
                        },
                    },
                    "responses": {"201": {"description": "Registered"}},
                },
            },
            "/api/v1/automation/local-paths": {
                "get": {
                    "operationId": "getAutomationLocalPaths",
                    "responses": {"200": {"description": "Approved local MCP paths"}},
                },
                "put": {
                    "operationId": "replaceAutomationLocalPaths",
                    "description": "An interactive Administrator can replace approved local MCP source and output roots.",
                    "responses": {"200": {"description": "Updated approved local MCP paths"}},
                },
            },
            "/api/v1/auth/automation-clients/{clientId}": {
                "delete": {
                    "operationId": "revokeAutomationClient",
                    "responses": {"204": {"description": "Revoked"}},
                }
            },
            "/api/v1/audit/events": {
                "get": {
                    "operationId": "listAuditEvents",
                    "responses": {"200": {"description": "Bounded content-free audit events"}},
                }
            },
            "/api/v1/settings/{settingKey}": {
                "get": {
                    "operationId": "getSetting",
                    "responses": {"200": {"description": "Setting"}},
                },
                "put": {
                    "operationId": "putSetting",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/SettingUpdate"}
                            }
                        },
                    },
                    "responses": {
                        "200": {"description": "Saved"},
                        "409": {"description": "Revision conflict"},
                    },
                },
            },
            "/api/v1/uploads": {
                "post": {
                    "operationId": "uploadSource",
                    "description": "Upload a source. A session-bound source candidate can set attach_to_session=false to retain project ownership without selecting it; the normal source-change impact and confirmation flow applies afterwards.",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "multipart/form-data": {
                                "schema": {
                                    "type": "object",
                                    "required": ["file"],
                                    "properties": {
                                        "file": {"type": "string", "format": "binary"},
                                        "session_id": {"type": "string"},
                                        "workspace_id": {"type": "string"},
                                        "purpose": {"type": "string", "default": "source"},
                                        "attach_to_session": {
                                            "type": "boolean",
                                            "default": True,
                                            "description": "Literal multipart true/false. False requires purpose=source and an explicit project session; it does not attach or select the candidate.",
                                        },
                                    },
                                }
                            }
                        },
                    },
                    "parameters": [
                        {
                            "name": "workspace_id",
                            "in": "query",
                            "schema": {"type": "string", "minLength": 1, "maxLength": 80},
                            "description": "Destination workspace; defaults to the caller's personal workspace for an unbound source.",
                        },
                        {
                            "name": "session_id",
                            "in": "query",
                            "schema": {"type": "string"},
                            "description": "Destination project session. Query and multipart selectors must agree.",
                        },
                    ],
                    "responses": {"201": {"description": "Uploaded"}},
                }
            },
            "/api/v1/sessions/{sessionId}/sources/url": {
                "post": {
                    "operationId": "downloadSourceUrl",
                    "security": [
                        {"cookieAuth": []},
                        {"bearerToken": []},
                        {"nativeOAuth": ["app.read", "app.write", "app.run"]},
                    ],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/SourceUrlRequest"}
                            }
                        },
                    },
                    "responses": {"202": {"description": "Queued"}},
                }
            },
            "/api/v1/sessions/{sessionId}/sources/reuse": {
                "post": {
                    "operationId": "reuseSource",
                    "security": [
                        {"cookieAuth": []},
                        {"bearerToken": []},
                        {"nativeOAuth": ["app.read", "app.write", "app.run"]},
                    ],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/SourceReuseRequest"}
                            }
                        },
                    },
                    "responses": {"202": {"description": "Queued"}},
                }
            },
            "/api/v1/artifacts": {
                "get": {
                    "operationId": "listArtifacts",
                    "parameters": [
                        {
                            "name": "view",
                            "in": "query",
                            "schema": {
                                "type": "string",
                                "enum": ["full", "compact", "summary"],
                                "default": "full",
                            },
                            "description": "Compact pages add project and passage labels. Summary preserves hashes and subtitle diagnostics while omitting artifact bodies and paths.",
                        },
                        {
                            "name": "role",
                            "in": "query",
                            "schema": {"type": "string"},
                            "description": "Exact role filter applied before limit and offset. Without it, the full and summary views leave out the single recordings of passages (role generation_take).",
                        },
                        {
                            "name": "kind",
                            "in": "query",
                            "schema": {"type": "string"},
                            "description": "Exact kind filter applied before limit and offset.",
                        },
                        {
                            "name": "media_type",
                            "in": "query",
                            "schema": {"type": "string", "enum": ["audio", "text"]},
                        },
                        {"name": "session_id", "in": "query", "schema": {"type": "string"}},
                        {"name": "output_only", "in": "query", "schema": {"type": "boolean"}},
                        {
                            "name": "limit",
                            "in": "query",
                            "schema": {"type": "integer", "minimum": 1, "maximum": 500},
                        },
                        {
                            "name": "offset",
                            "in": "query",
                            "schema": {"type": "integer", "minimum": 0, "default": 0},
                        },
                    ],
                    "responses": {
                        "200": {
                            "description": "Artifacts. With session_id, total counts the listed files and single_recordings those left out."
                        }
                    },
                }
            },
            "/api/v1/sessions/{sessionId}/outputs/{artifactId}": {
                "delete": {
                    "operationId": "deleteOutputArtifact",
                    "responses": {
                        "200": {"description": "Output removed"},
                        "409": {"description": "Artifact is not a removable output"},
                    },
                }
            },
            "/api/v1/artifacts/{artifactId}/content": {
                "get": {
                    "operationId": "getArtifactContent",
                    "responses": {"200": {"description": "Range-capable artifact content"}},
                }
            },
            "/api/v1/artifacts/{artifactId}/pdf": {
                "get": {
                    "operationId": "inspectPdf",
                    "parameters": [
                        {
                            "name": "first_page_side",
                            "in": "query",
                            "required": False,
                            "schema": {
                                "type": "string",
                                "enum": ["left", "right"],
                                "default": "right",
                            },
                        }
                    ],
                    "responses": {"200": {"description": "PDF geometry"}},
                }
            },
            "/api/v1/sessions/{sessionId}/workflow": {
                "get": {
                    "operationId": "getWorkflow",
                    "parameters": [
                        {
                            "name": "view",
                            "in": "query",
                            "schema": {
                                "type": "string",
                                "enum": ["full", "summary"],
                                "default": "full",
                            },
                            "description": "Summary omits artifact bodies and local paths while retaining workflow status and selections.",
                        }
                    ],
                    "responses": {"200": {"description": "Workflow snapshot"}},
                }
            },
            "/api/v1/sessions/{sessionId}/workflow-plans": {
                "post": {
                    "operationId": "createWorkflowPlan",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/WorkflowPlanCreateRequest"}
                            }
                        },
                    },
                    "responses": {"201": {"description": "Immutable workflow execution preview"}},
                }
            },
            "/api/v1/workflow-plans/{planId}": {
                "get": {
                    "operationId": "getWorkflowPlan",
                    "responses": {"200": {"description": "Immutable workflow execution preview"}},
                }
            },
            "/api/v1/workflow-plans/{planId}/execute": {
                "post": {
                    "operationId": "executeWorkflowPlan",
                    "parameters": [
                        {
                            "name": "Idempotency-Key",
                            "in": "header",
                            "required": True,
                            "schema": {
                                "type": "string",
                                "minLength": 8,
                                "maxLength": 200,
                            },
                        }
                    ],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "$ref": "#/components/schemas/WorkflowPlanExecuteRequest"
                                }
                            }
                        },
                    },
                    "responses": {
                        "202": {"description": "Exact plan consumed and queued"},
                        "409": {
                            "description": "Plan stale, consumed, expired, or confirmation missing"
                        },
                    },
                }
            },
            "/api/v1/sessions/{sessionId}/stages/{stageKey}/run": {
                "post": {
                    "operationId": "runWorkflowStage",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "additionalProperties": True,
                                }
                            }
                        },
                    },
                    "responses": {"202": {"description": "Queued"}},
                }
            },
            "/api/v1/sessions/{sessionId}/stages/{stageKey}/artifacts": {
                "get": {
                    "operationId": "listStageArtifacts",
                    "parameters": [
                        {
                            "name": "sessionId",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string", "format": "uuid"},
                        },
                        {
                            "name": "stageKey",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string"},
                        },
                        {
                            "name": "limit",
                            "in": "query",
                            "required": False,
                            "schema": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 100,
                                "default": 50,
                            },
                        },
                        {
                            "name": "before_version",
                            "in": "query",
                            "required": False,
                            "schema": {"type": "integer", "minimum": 1},
                            "description": (
                                "Return versions older than this exclusive version cursor."
                            ),
                        },
                    ],
                    "responses": {"200": {"description": "Stage artifact history page"}},
                }
            },
            "/api/v1/sessions/{sessionId}/stages/{stageKey}/artifacts/{artifactId}": {
                "delete": {
                    "operationId": "trashStageArtifact",
                    "parameters": [
                        {
                            "name": "sessionId",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string", "format": "uuid"},
                        },
                        {
                            "name": "stageKey",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string"},
                        },
                        {
                            "name": "artifactId",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string", "format": "uuid"},
                        },
                    ],
                    "responses": {
                        "200": {"description": "Historical stage result moved to trash"},
                        "409": {"description": "Artifact is selected or still has derived results"},
                    },
                }
            },
            "/api/v1/sessions/{sessionId}/stages/{stageKey}/impact": {
                "get": {
                    "operationId": "getStageRerunImpact",
                    "parameters": [
                        {
                            "name": "audio",
                            "in": "query",
                            "required": False,
                            "description": "1 also counts the blocks a new prepare_text run would leave without their audio (audio_impact). It segments the text, stores nothing, and needs permission to run the project.",
                            "schema": {"type": "string", "enum": ["0", "1"]},
                        }
                    ],
                    "responses": {"200": {"description": "Rerun lineage impact"}},
                }
            },
            "/api/v1/sessions/{sessionId}/stages/{stageKey}/settings-mismatches": {
                "get": {
                    "operationId": "getStageSettingsMismatches",
                    "responses": {
                        "200": {
                            "description": "Prerequisite settings changed since the stored artifacts were created"
                        }
                    },
                }
            },
            "/api/v1/sessions/{sessionId}/stages/{stageKey}/selection": {
                "put": {
                    "operationId": "selectStageArtifact",
                    "security": [
                        {"cookieAuth": []},
                        {"bearerToken": []},
                        {"nativeOAuth": ["app.write"]},
                    ],
                    "parameters": [
                        {
                            "name": "If-Match",
                            "in": "header",
                            "required": True,
                            "description": "Current selection revision from the stage artifacts response, optionally quoted.",
                            "schema": {"type": "string"},
                        }
                    ],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/StageSelectionUpdate"}
                            }
                        },
                    },
                    "responses": {
                        "200": {"description": "Stage selection updated"},
                        "409": {"description": "Revision conflict"},
                        "428": {
                            "description": "If-Match must contain a parseable current selection revision."
                        },
                    },
                }
            },
            "/api/v1/sessions/{sessionId}/subtitles": {
                "get": {
                    "operationId": "getSubtitleComparison",
                    "parameters": [
                        {
                            "name": "stage",
                            "in": "query",
                            "required": False,
                            "description": "Only this stage; available_stages names the others.",
                            "schema": {
                                "type": "string",
                                "enum": [
                                    "transcription",
                                    "correction",
                                    "translation",
                                    "tts_optimization",
                                ],
                            },
                        },
                        {
                            "name": "rows",
                            "in": "query",
                            "required": False,
                            "description": "false leaves the comparison rows out.",
                            "schema": {"type": "boolean", "default": True},
                        },
                    ],
                    "responses": {"200": {"description": "Aligned subtitle revisions"}},
                }
            },
            "/api/v1/sessions/{sessionId}/subtitles/{stage}/review": {
                "post": {
                    "operationId": "saveSubtitleReview",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/SubtitleReviewRequest"}
                            }
                        },
                    },
                    "responses": {
                        "201": {"description": "Reviewed revision"},
                        "409": {"description": "Revision conflict"},
                    },
                }
            },
            "/api/v1/sessions/{sessionId}/subtitles/{stage}/passage-review": {
                "post": {
                    "operationId": "saveSubtitlePassageReview",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "$ref": "#/components/schemas/SubtitlePassageReviewRequest"
                                }
                            }
                        },
                    },
                    "responses": {
                        "201": {
                            "description": "Canonical spoken passages saved and display cues recomposed"
                        },
                        "409": {"description": "Source, composition settings or revision conflict"},
                        "422": {"description": "Invalid passage edit"},
                    },
                    "security": [
                        {"cookieAuth": []},
                        {"bearerToken": []},
                        {"nativeOAuth": ["app.write"]},
                    ],
                }
            },
            "/api/v1/sessions/{sessionId}/subtitles/{stage}/rows": {
                "post": {
                    "operationId": "saveSubtitleRows",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/SubtitleRowsRequest"}
                            }
                        },
                    },
                    "responses": {
                        "200": {"description": "The rows can be saved (dry_run)"},
                        "201": {"description": "Rows saved exactly as they were sent"},
                        "409": {"description": "Source or revision conflict"},
                        "422": {"description": "A row that cannot be shown"},
                    },
                    "security": [
                        {"cookieAuth": []},
                        {"bearerToken": []},
                        {"nativeOAuth": ["app.write"]},
                    ],
                }
            },
            "/api/v1/sessions/{sessionId}/subtitles/{stage}/layout": {
                "post": {
                    "operationId": "laySubtitlesOutAgain",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/SubtitleLayoutRequest"}
                            }
                        },
                    },
                    "responses": {
                        "200": {"description": "The rows can be laid out again (dry_run)"},
                        "201": {"description": "All rows laid out by the present limits"},
                        "409": {"description": "Source, limits or revision conflict"},
                        "422": {"description": "A passage that cannot be laid out"},
                    },
                    "security": [
                        {"cookieAuth": []},
                        {"bearerToken": []},
                        {"nativeOAuth": ["app.write"]},
                    ],
                }
            },
            "/api/v1/sessions/{sessionId}/subtitles/catalog": {
                "get": {
                    "operationId": "listSubtitleReviewArtifacts",
                    "responses": {"200": {"description": "Reviewable subtitle artifact catalog"}},
                }
            },
            "/api/v1/sessions/{sessionId}/subtitles/review": {
                "get": {
                    "operationId": "getExactSubtitleReview",
                    "parameters": [
                        {
                            "name": "artifact_id",
                            "in": "query",
                            "required": True,
                            "schema": {
                                "type": "array",
                                "items": {"type": "string"},
                                "minItems": 1,
                                "maxItems": 4,
                            },
                            "style": "form",
                            "explode": True,
                        }
                    ],
                    "responses": {
                        "200": {
                            "description": "Exact immutable subtitle revisions aligned for review"
                        },
                        "422": {"description": "Invalid artifact selection"},
                    },
                }
            },
            "/api/v1/sessions/{sessionId}/subtitle-evidence": {
                "get": {
                    "operationId": "listSubtitleEvidence",
                    "parameters": [
                        {
                            "name": "source_artifact_id",
                            "in": "query",
                            "required": False,
                            "schema": {"type": "string"},
                        },
                        {
                            "name": "include_referenced",
                            "in": "query",
                            "required": False,
                            "description": "Also include evidence referenced by this exact subtitle artifact's saved revision. Requires source_artifact_id.",
                            "schema": {"type": "boolean", "default": False},
                        },
                    ],
                    "responses": {"200": {"description": "Bounded subtitle evidence requests"}},
                },
                "post": {
                    "operationId": "requestSubtitleEvidence",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "$ref": "#/components/schemas/SubtitleEvidenceCreateRequest"
                                }
                            }
                        },
                    },
                    "responses": {
                        "202": {"description": "Subtitle evidence request queued"},
                        "422": {"description": "Invalid cue, route, or audio model"},
                    },
                },
            },
            "/api/v1/subtitle-evidence/{evidenceId}": {
                "get": {
                    "operationId": "getSubtitleEvidence",
                    "responses": {
                        "200": {"description": "Subtitle evidence candidates and provenance"},
                        "404": {"description": "Evidence request not found"},
                    },
                }
            },
            "/api/v1/sessions/{sessionId}/subtitle-evidence/{evidenceId}/resolve": {
                "post": {
                    "operationId": "resolveSubtitleEvidence",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "$ref": "#/components/schemas/SubtitleEvidenceResolveRequest"
                                }
                            }
                        },
                    },
                    "responses": {
                        "200": {"description": "Subtitle evidence resolution stored"},
                        "409": {"description": "Evidence state conflict"},
                    },
                }
            },
            "/api/v1/sessions/{sessionId}/pdf/apply": {
                "post": {
                    "operationId": "applyPdfEdits",
                    "description": "Create a derived PDF and provenance with current project RUN authority and readable source bytes. The source remains unchanged.",
                    "x-required-scopes": ["app.read", "app.run"],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/PdfEditRequest"}
                            }
                        },
                    },
                    "responses": {
                        "202": {"description": "Queued"},
                        "403": {"description": "Processing is not permitted"},
                        "404": {"description": "Session or source artifact not found"},
                    },
                }
            },
            "/api/v1/sessions/{sessionId}/bundle": {
                "post": {
                    "operationId": "exportSessionBundle",
                    "description": "Queue a session bundle with current project RUN authority. A retry key replays only an authorized matching bundle job.",
                    "x-required-scopes": ["app.read", "app.run"],
                    "parameters": [
                        {
                            "name": "Idempotency-Key",
                            "in": "header",
                            "required": False,
                            "description": "Required for automation-client writes; optional for browser/API-token writes.",
                            "schema": {"type": "string", "minLength": 8, "maxLength": 200},
                        }
                    ],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/BundleExportRequest"}
                            }
                        },
                    },
                    "responses": {
                        "202": {"description": "Bundle queued or authorized replay"},
                        "403": {"description": "Project RUN authority required"},
                        "404": {"description": "Session or receipt job unavailable"},
                        "409": {"description": "Command state or idempotency conflict"},
                        "422": {"description": "Invalid bundle command fields"},
                    },
                }
            },
            "/api/v1/session-bundles/import": {
                "post": {
                    "operationId": "importSessionBundle",
                    "description": "Queue an artifact archive import into the source artifact's workspace with current source READ, workspace creation and RUN authority.",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/BundleImportRequest"}
                            }
                        },
                    },
                    "responses": {
                        "202": {"description": "Queued"},
                        "403": {"description": "Current READ, WRITE and RUN scopes required"},
                        "404": {
                            "description": "Source artifact or destination workspace unavailable"
                        },
                        "422": {"description": "Invalid bundle import fields"},
                    },
                }
            },
            "/api/v1/providers": {
                "get": {
                    "operationId": "listProviders",
                    "responses": {"200": {"description": "Providers"}},
                },
                "post": {
                    "operationId": "createProvider",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/ProviderCreate"}
                            }
                        },
                    },
                    "responses": {"201": {"description": "Created"}},
                },
            },
            "/api/v1/providers/profiles": {
                "get": {
                    "operationId": "listProviderProfiles",
                    "responses": {"200": {"description": "LiteLLM provider profiles"}},
                }
            },
            "/api/v1/providers/{providerId}": {
                "patch": {
                    "operationId": "updateProvider",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/ProviderUpdate"}
                            }
                        },
                    },
                    "responses": {
                        "200": {"description": "Updated"},
                        "409": {"description": "Revision conflict"},
                    },
                },
                "delete": {
                    "operationId": "deleteProvider",
                    "responses": {
                        "204": {"description": "Deleted"},
                        "409": {"description": "Replacement required"},
                    },
                },
            },
            "/api/v1/providers/{providerId}/models": {
                "get": {
                    "operationId": "listProviderModels",
                    "responses": {"200": {"description": "Models"}},
                },
                "post": {
                    "operationId": "createProviderModel",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/ModelCreate"}
                            }
                        },
                    },
                    "responses": {"201": {"description": "Created"}},
                },
            },
            "/api/v1/providers/{providerId}/models/refresh": {
                "post": {
                    "operationId": "refreshProviderModels",
                    "responses": {"200": {"description": "Provider models discovered"}},
                }
            },
            "/api/v1/providers/{providerId}/test": {
                "post": {
                    "operationId": "testProvider",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/ProviderTestRequest"}
                            }
                        },
                    },
                    "responses": {
                        "200": {"description": "Provider ready"},
                        "422": {"description": "Provider test failed"},
                    },
                }
            },
            "/api/v1/providers/{providerId}/models/{modelId}": {
                "patch": {
                    "operationId": "updateProviderModel",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/ModelUpdate"}
                            }
                        },
                    },
                    "responses": {
                        "200": {"description": "Updated"},
                        "409": {"description": "Revision conflict"},
                    },
                },
                "delete": {
                    "operationId": "deleteProviderModel",
                    "responses": {
                        "204": {"description": "Deleted"},
                        "409": {"description": "Replacement required"},
                    },
                },
            },
            "/api/v1/voices": {
                "get": {
                    "operationId": "listVoices",
                    "responses": {"200": {"description": "Voices"}},
                },
                "post": {
                    "operationId": "createVoice",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/VoiceCreate"}
                            }
                        },
                    },
                    "responses": {"201": {"description": "Created"}},
                },
            },
            "/api/v1/voices/{voiceId}": {
                "patch": {
                    "operationId": "updateVoice",
                    "parameters": [
                        {
                            "name": "If-Match",
                            "in": "header",
                            "required": True,
                            "schema": {"type": "string"},
                        }
                    ],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/VoiceUpdate"}
                            }
                        },
                    },
                    "responses": {
                        "200": {"description": "Updated"},
                        "409": {"description": "Revision conflict"},
                    },
                },
                "delete": {
                    "operationId": "deleteVoice",
                    "parameters": [
                        {
                            "name": "If-Match",
                            "in": "header",
                            "required": True,
                            "schema": {"type": "string"},
                        }
                    ],
                    "responses": {
                        "204": {"description": "Deleted"},
                        "409": {"description": "Revision conflict or bundled voice"},
                    },
                },
            },
            "/api/v1/voices/{voiceId}/samples": {
                "get": {
                    "operationId": "listVoiceSamples",
                    "responses": {"200": {"description": "Samples"}},
                },
                "post": {
                    "operationId": "uploadVoiceSample",
                    "description": (
                        "Provide the current voice revision as multipart expected_revision or If-Match. "
                        "A parseable expected_revision takes precedence; if it is missing or cannot be "
                        "parsed as an integer, If-Match is used. Missing or invalid revision inputs return "
                        "428; a revision that no longer matches returns 409."
                    ),
                    "requestBody": {
                        "required": True,
                        "content": {
                            "multipart/form-data": {
                                "schema": {
                                    "type": "object",
                                    "required": ["file"],
                                    "properties": {
                                        "file": {"type": "string", "format": "binary"},
                                        "expected_revision": {
                                            "type": "integer",
                                            "description": (
                                                "Current voice revision. A parseable value "
                                                "takes precedence over If-Match; if absent or unparseable, the header is used."
                                            ),
                                        },
                                        "noise_reduction": {
                                            "type": "string",
                                            "enum": ["none", "deepfilternet2"],
                                            "default": "none",
                                            "description": "Optional local microphone cleanup before normalization. The selected model downloads on first use; the original recording is retained.",
                                        },
                                    },
                                }
                            }
                        },
                    },
                    "parameters": [
                        {
                            "name": "If-Match",
                            "in": "header",
                            "required": False,
                            "schema": {"type": "string"},
                            "description": (
                                "Current voice revision, used when multipart expected_revision is absent or "
                                "cannot be parsed as an integer."
                            ),
                        }
                    ],
                    "responses": {
                        "202": {"description": "Queued"},
                        "409": {"description": "Revision conflict"},
                        "428": {
                            "description": "A parseable current voice revision is required in expected_revision or If-Match."
                        },
                    },
                },
            },
            "/api/v1/voices/{voiceId}/samples/from-preview": {
                "post": {
                    "operationId": "createVoiceSampleFromPreview",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/VoiceDesignedSampleCreate"}
                            }
                        },
                    },
                    "responses": {
                        "202": {"description": "Managed Breeze preview promotion queued"}
                    },
                }
            },
            "/api/v1/voices/{voiceId}/samples/{sampleId}": {
                "delete": {
                    "operationId": "deleteVoiceSample",
                    "parameters": [
                        {
                            "name": "If-Match",
                            "in": "header",
                            "required": True,
                            "schema": {"type": "string"},
                        }
                    ],
                    "responses": {
                        "200": {"description": "Deleted"},
                        "409": {"description": "Revision conflict or bundled voice"},
                    },
                }
            },
            "/api/v1/voices/{voiceId}/samples/{sampleId}/replace": {
                "post": {
                    "operationId": "replaceVoiceSample",
                    "description": (
                        "If-Match must contain the current voice revision. Multipart expected_revision "
                        "is not used for replacement. Missing or invalid If-Match returns 428; a revision "
                        "that no longer matches returns 409."
                    ),
                    "requestBody": {
                        "required": True,
                        "content": {
                            "multipart/form-data": {
                                "schema": {
                                    "type": "object",
                                    "required": ["file"],
                                    "properties": {
                                        "file": {"type": "string", "format": "binary"},
                                        "noise_reduction": {
                                            "type": "string",
                                            "enum": ["none", "deepfilternet2"],
                                            "default": "none",
                                            "description": "Optional local cleanup of the replacement recording before normalization; preserves the raw upload.",
                                        },
                                    },
                                }
                            }
                        },
                    },
                    "parameters": [
                        {
                            "name": "If-Match",
                            "in": "header",
                            "required": True,
                            "schema": {"type": "string"},
                        }
                    ],
                    "responses": {
                        "202": {"description": "Replacement queued"},
                        "409": {"description": "Revision conflict or bundled voice"},
                        "428": {
                            "description": "If-Match must contain a parseable current voice revision."
                        },
                    },
                }
            },
            "/api/v1/voices/{voiceId}/samples/{sampleId}/transcribe": {
                "post": {
                    "operationId": "transcribeVoiceSample",
                    "responses": {"202": {"description": "Transcription queued"}},
                }
            },
            "/api/v1/voices/{voiceId}/samples/{sampleId}/transcript": {
                "patch": {
                    "operationId": "reviewVoiceSampleTranscript",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/VoiceTranscriptReview"}
                            }
                        },
                    },
                    "responses": {"200": {"description": "Transcript reviewed"}},
                }
            },
            "/api/v1/voices/{voiceId}/providers/{serviceId}": {
                "post": {
                    "operationId": "publishVoiceToProvider",
                    "parameters": [
                        {
                            "name": "If-Match",
                            "in": "header",
                            "required": True,
                            "schema": {"type": "string"},
                        }
                    ],
                    "responses": {"202": {"description": "Provider upload queued"}},
                },
                "delete": {
                    "operationId": "removeVoiceFromProvider",
                    "parameters": [
                        {
                            "name": "If-Match",
                            "in": "header",
                            "required": True,
                            "schema": {"type": "string"},
                        }
                    ],
                    "responses": {
                        "202": {"description": "Provider deletion queued"},
                        "409": {"description": "Revision conflict or unowned legacy registration"},
                        "422": {"description": "Provider deletion unsupported"},
                    },
                },
            },
            "/api/v1/rvc/models": {
                "get": {
                    "operationId": "listRvcModels",
                    "responses": {"200": {"description": "RVC readiness and models"}},
                },
                "post": {
                    "operationId": "uploadRvcModel",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/RvcModelUploadRequest"}
                            }
                        },
                    },
                    "responses": {"202": {"description": "Queued"}},
                },
            },
            "/api/v1/rvc/convert": {
                "post": {
                    "operationId": "convertWithRvc",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/RvcConvertRequest"}
                            }
                        },
                    },
                    "responses": {"202": {"description": "Queued"}},
                }
            },
            "/api/v1/jobs/{jobId}": {
                "get": {
                    "operationId": "getJob",
                    "responses": {"200": {"description": "Job"}},
                }
            },
            "/api/v1/jobs/{jobId}/logs": {
                "get": {
                    "operationId": "getJobLogs",
                    "responses": {"200": {"description": "Durable job event and log timeline"}},
                }
            },
            "/api/v1/jobs/{jobId}/video-tail-decision": {
                "post": {
                    "operationId": "decideExportVideoTail",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["action"],
                                    "properties": {
                                        "action": {"type": "string", "enum": ["stop", "extend"]}
                                    },
                                }
                            }
                        },
                    },
                    "responses": {
                        "200": {"description": "Export stopped"},
                        "202": {"description": "Export continuing with an extended video"},
                        "409": {
                            "description": "Warning already handled or export not awaiting a decision"
                        },
                    },
                }
            },
            "/api/v1/jobs/{jobId}/cancel": {
                "post": {
                    "operationId": "cancelJob",
                    "responses": {"200": {"description": "Cancellation requested"}},
                }
            },
        },
        "components": {
            "schemas": schemas,
            "securitySchemes": {
                "projectLinkSession": {
                    "type": "apiKey",
                    "in": "header",
                    "name": "X-Pandrator-Project-Link",
                    "description": "Requires the matching HttpOnly pandrator_link_<linkId without hyphens> cookie issued by redeemProjectLink. The header is a nonsecret selector, never authentication by itself. Account cookies and bearer credentials cannot substitute for visitor authentication.",
                },
                "bearerToken": {"type": "http", "scheme": "bearer"},
                "cookieAuth": {"type": "apiKey", "in": "cookie", "name": "pandrator_session"},
                "nativeOAuth": {
                    "type": "oauth2",
                    "flows": {
                        "authorizationCode": {
                            "authorizationUrl": "/api/v1/auth/automation/authorize",
                            "tokenUrl": "/api/v1/auth/automation/token",
                            "scopes": {
                                "app.read": "Read application state.",
                                "app.write": "Change reversible application state.",
                                "app.run": "Start durable application work.",
                                "app.cancel": "Cancel durable application work.",
                                "app.workspaces.enroll": "Explicitly approve this credential for newly created or invited workspaces.",
                                "app.admin": "Administer user accounts and authorize model installation. Current Administrator role is also required.",
                                "app.credentials.read": "Inspect credential status.",
                                "app.credentials.write": "Change credential references.",
                                "manager.read": "Inspect Manager state and plans.",
                                "manager.runtime": "Control managed runtime services.",
                                "manager.mutate": "Execute approved Manager plans.",
                            },
                        }
                    },
                },
            },
        },
    }
    paths = document["paths"]

    def operation(
        operation_id: str,
        description: str,
        schema: str | None = None,
        status: str = "200",
    ) -> dict:
        value = {
            "operationId": operation_id,
            "responses": {status: {"description": description}},
        }
        if schema:
            value["requestBody"] = {
                "required": True,
                "content": {
                    "application/json": {"schema": {"$ref": f"#/components/schemas/{schema}"}}
                },
            }
        return value

    def idempotency_header(*, required: bool) -> dict:
        return {
            "name": "Idempotency-Key",
            "in": "header",
            "required": required,
            "description": (
                "Automation principals require it; browser writes may omit it. "
                "Use it for safe retries."
            ),
            "schema": {"type": "string", "minLength": 8, "maxLength": 200},
        }

    def artifact_preview_operation(
        operation_id: str,
        *,
        prepare: bool,
        waveform: bool = False,
    ) -> dict:
        scopes = ["app.read", "app.run"] if prepare else ["app.read"]
        value = {
            "operationId": operation_id,
            "description": (
                "Prepare a media derivative with current resource RUN permission. "
                "Browser requests require X-CSRF-Token. Query parameters match the read operation."
                if prepare
                else "Read an existing media derivative or authorized active job without creating work. "
                "A cache miss returns preview_preparation_required with a current can_prepare hint."
            ),
            "x-required-scopes": scopes,
            "security": [
                {"cookieAuth": []},
                {"bearerToken": []},
                {"nativeOAuth": scopes},
            ],
            "responses": {
                "200": {"description": "Existing preview or waveform peaks"},
                "202": {"description": "Authorized preview job queued or running"},
                "403": {"description": "Required scope, project role or browser CSRF check denied"},
                "404": {"description": "Unknown, deleted or inaccessible source"},
                "409": {
                    "description": (
                        "Source changed or preparation conflicted"
                        if prepare
                        else "Preview is not prepared; details.can_prepare is a hint for an explicit POST"
                    )
                },
                "410": {"description": "The managed source file is missing"},
                "422": {"description": "Invalid waveform bounds or unsupported media"},
            },
        }
        if waveform:
            value["parameters"] = [
                {
                    "name": "points",
                    "in": "query",
                    "required": False,
                    "schema": {"type": "integer", "minimum": 128, "maximum": 5000, "default": 1600},
                },
                {
                    "name": "start_ms",
                    "in": "query",
                    "required": False,
                    "schema": {"type": "integer", "minimum": 0},
                },
                {
                    "name": "end_ms",
                    "in": "query",
                    "required": False,
                    "description": "End of a positive window of at most ten minutes.",
                    "schema": {"type": "integer", "minimum": 1},
                },
            ]
        return value

    # Parity-workspace operations are declared alongside their Pydantic DTOs;
    # this block is also the source used to generate the checked-in TS client.
    paths.update(
        {
            "/api/v1/sessions/{sessionId}/assistant-work": {
                "get": {
                    "operationId": "listAssistantWork",
                    "responses": {
                        "200": {
                            "description": "Runs of assistants that are open in the project",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/AssistantWorkResponse"}
                                }
                            },
                        }
                    },
                }
            },
            "/api/v1/sessions/{sessionId}/dispatch-runs": {
                "post": {
                    "operationId": "createDispatchRun",
                    "parameters": [idempotency_header(required=False)],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/DispatchRunCreateRequest"}
                            }
                        },
                    },
                    "responses": {"201": {"description": "Dispatch run created"}},
                },
                "get": {
                    "operationId": "listDispatchRuns",
                    "responses": {"200": {"description": "Dispatch run metadata"}},
                },
            },
            "/api/v1/dispatch-runs/{runId}": {
                "get": {
                    "operationId": "getDispatchRun",
                    "responses": {"200": {"description": "Dispatch run metadata"}},
                }
            },
            "/api/v1/dispatch-runs/{runId}/claim": {
                "post": {
                    "operationId": "claimDispatchBatch",
                    "parameters": [idempotency_header(required=True)],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/DispatchBatchClaimRequest"}
                            }
                        },
                    },
                    "responses": {
                        "200": {
                            "description": "Claimed subtitle batch, or the receipt of a run that this call finished",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "anyOf": [
                                            {
                                                "$ref": "#/components/schemas/DispatchBatchClaimResponse"
                                            },
                                            {
                                                "$ref": "#/components/schemas/DispatchBatchSubmitResponse"
                                            },
                                        ]
                                    }
                                }
                            },
                        }
                    },
                }
            },
            "/api/v1/dispatch-batches/{batchId}/split-boundaries": {
                "post": {
                    "operationId": "inspectDispatchSplitBoundaries",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "$ref": "#/components/schemas/DispatchSplitBoundariesRequest"
                                }
                            }
                        },
                    },
                    "responses": {
                        "200": {
                            "description": "Bounded verified source-word split anchors; requires an active matching lease."
                        }
                    },
                }
            },
            "/api/v1/dispatch-batches/{batchId}/renew": {
                "post": {
                    "operationId": "renewDispatchBatch",
                    "parameters": [idempotency_header(required=False)],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/DispatchBatchRenewRequest"}
                            }
                        },
                    },
                    "responses": {"200": {"description": "Lease renewed"}},
                }
            },
            "/api/v1/dispatch-batches/{batchId}/release": {
                "post": {
                    "operationId": "releaseDispatchBatch",
                    "parameters": [idempotency_header(required=False)],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "$ref": "#/components/schemas/DispatchBatchReleaseRequest"
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Batch returned to ready"}},
                }
            },
            "/api/v1/dispatch-batches/{batchId}/submit": {
                "post": {
                    "operationId": "submitDispatchBatch",
                    "parameters": [idempotency_header(required=True)],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "$ref": "#/components/schemas/DispatchBatchSubmitRequest"
                                }
                            }
                        },
                    },
                    "responses": {
                        "200": {
                            "description": "Batch accepted",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "$ref": "#/components/schemas/DispatchBatchSubmitResponse"
                                    }
                                }
                            },
                        },
                        "202": {
                            "description": "Batch accepted; finalization continues",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "$ref": "#/components/schemas/DispatchBatchSubmitResponse"
                                    }
                                }
                            },
                        },
                    },
                }
            },
            "/api/v1/sessions/{sessionId}/source-cleaning-dispatch-runs": {
                "post": {
                    "operationId": "createSourceCleaningDispatchRun",
                    "parameters": [idempotency_header(required=False)],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "$ref": "#/components/schemas/SourceCleaningDispatchRunCreateRequest"
                                }
                            }
                        },
                    },
                    "responses": {
                        "202": {"description": "Deterministic PDF/EPUB preparation queued"}
                    },
                },
                "get": {
                    "operationId": "listSourceCleaningDispatchRuns",
                    "responses": {"200": {"description": "Source-cleaning dispatch run metadata"}},
                },
            },
            "/api/v1/source-cleaning-dispatch-runs/{runId}": {
                "get": {
                    "operationId": "getSourceCleaningDispatchRun",
                    "responses": {"200": {"description": "Source-cleaning dispatch run metadata"}},
                }
            },
            "/api/v1/source-cleaning-dispatch-runs/{runId}/claim": {
                "post": {
                    "operationId": "claimSourceCleaningDispatchBatch",
                    "parameters": [idempotency_header(required=True)],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/DispatchBatchClaimRequest"}
                            }
                        },
                    },
                    "responses": {
                        "200": {
                            "description": "Claimed source-cleaning phase packet, or the receipt of a run that this call finished",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "anyOf": [
                                            {
                                                "$ref": "#/components/schemas/SourceCleaningDispatchBatchClaimResponse"
                                            },
                                            {
                                                "$ref": "#/components/schemas/SourceCleaningDispatchBatchSubmitResponse"
                                            },
                                        ]
                                    }
                                }
                            },
                        }
                    },
                }
            },
            "/api/v1/source-cleaning-dispatch-batches/{batchId}/renew": {
                "post": {
                    "operationId": "renewSourceCleaningDispatchBatch",
                    "parameters": [idempotency_header(required=False)],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/DispatchBatchRenewRequest"}
                            }
                        },
                    },
                    "responses": {"200": {"description": "Lease renewed"}},
                }
            },
            "/api/v1/source-cleaning-dispatch-batches/{batchId}/release": {
                "post": {
                    "operationId": "releaseSourceCleaningDispatchBatch",
                    "parameters": [idempotency_header(required=False)],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "$ref": "#/components/schemas/DispatchBatchReleaseRequest"
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Phase returned to ready"}},
                }
            },
            "/api/v1/source-cleaning-dispatch-batches/{batchId}/inspect": {
                "post": {
                    "operationId": "inspectSourceCleaningDispatchExtraction",
                    "parameters": [idempotency_header(required=True)],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "$ref": "#/components/schemas/SourceCleaningDispatchInspectionRequest"
                                }
                            }
                        },
                    },
                    "responses": {
                        "200": {
                            "description": "Extraction inspection result and promoted evidence scope",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "$ref": "#/components/schemas/SourceCleaningDispatchInspectionResponse"
                                    }
                                }
                            },
                        }
                    },
                }
            },
            "/api/v1/source-cleaning-dispatch-batches/{batchId}/submit": {
                "post": {
                    "operationId": "submitSourceCleaningDispatchBatch",
                    "parameters": [idempotency_header(required=True)],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "$ref": "#/components/schemas/SourceCleaningDispatchBatchSubmitRequest"
                                }
                            }
                        },
                    },
                    "responses": {
                        "200": {
                            "description": "Phase accepted",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "$ref": "#/components/schemas/SourceCleaningDispatchBatchSubmitResponse"
                                    }
                                }
                            },
                        },
                        "202": {
                            "description": "Phase accepted; finalization continues",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "$ref": "#/components/schemas/SourceCleaningDispatchBatchSubmitResponse"
                                    }
                                }
                            },
                        },
                    },
                }
            },
            "/api/v1/sessions/{sessionId}/speech-optimization-dispatch-runs": {
                "post": {
                    "operationId": "createSpeechOptimizationDispatchRun",
                    "parameters": [idempotency_header(required=False)],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "$ref": "#/components/schemas/SpeechOptimizationDispatchRunCreateRequest"
                                }
                            }
                        },
                    },
                    "responses": {
                        "201": {"description": "Passive speech-optimization run created"}
                    },
                },
                "get": {
                    "operationId": "listSpeechOptimizationDispatchRuns",
                    "responses": {
                        "200": {"description": "Speech-optimization dispatch run metadata"}
                    },
                },
            },
            "/api/v1/speech-optimization-dispatch-runs/{runId}": {
                "get": {
                    "operationId": "getSpeechOptimizationDispatchRun",
                    "responses": {
                        "200": {"description": "Speech-optimization dispatch run metadata"}
                    },
                }
            },
            "/api/v1/speech-optimization-dispatch-runs/{runId}/claim": {
                "post": {
                    "operationId": "claimSpeechOptimizationDispatchBatch",
                    "parameters": [idempotency_header(required=True)],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/DispatchBatchClaimRequest"}
                            }
                        },
                    },
                    "responses": {
                        "200": {
                            "description": "Claimed speech-text optimization batch, or the receipt of a run that this call finished",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "anyOf": [
                                            {
                                                "$ref": "#/components/schemas/SpeechOptimizationDispatchBatchClaimResponse"
                                            },
                                            {
                                                "$ref": "#/components/schemas/SpeechOptimizationDispatchBatchSubmitResponse"
                                            },
                                        ]
                                    }
                                }
                            },
                        }
                    },
                }
            },
            "/api/v1/speech-optimization-dispatch-batches/{batchId}/renew": {
                "post": {
                    "operationId": "renewSpeechOptimizationDispatchBatch",
                    "parameters": [idempotency_header(required=False)],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/DispatchBatchRenewRequest"}
                            }
                        },
                    },
                    "responses": {"200": {"description": "Lease renewed"}},
                }
            },
            "/api/v1/speech-optimization-dispatch-batches/{batchId}/release": {
                "post": {
                    "operationId": "releaseSpeechOptimizationDispatchBatch",
                    "parameters": [idempotency_header(required=False)],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "$ref": "#/components/schemas/DispatchBatchReleaseRequest"
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Batch returned to ready"}},
                }
            },
            "/api/v1/speech-optimization-dispatch-batches/{batchId}/submit": {
                "post": {
                    "operationId": "submitSpeechOptimizationDispatchBatch",
                    "parameters": [idempotency_header(required=True)],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "$ref": "#/components/schemas/SpeechOptimizationDispatchBatchSubmitRequest"
                                }
                            }
                        },
                    },
                    "responses": {
                        "200": {
                            "description": "Speech-text batch accepted",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "$ref": "#/components/schemas/SpeechOptimizationDispatchBatchSubmitResponse"
                                    }
                                }
                            },
                        },
                        "202": {
                            "description": "Batch accepted; finalization continues",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "$ref": "#/components/schemas/SpeechOptimizationDispatchBatchSubmitResponse"
                                    }
                                }
                            },
                        },
                    },
                }
            },
            "/api/v1/sessions/{sessionId}/media-edit-dispatch-runs": {
                "post": {
                    "operationId": "createMediaEditDispatchRun",
                    "parameters": [idempotency_header(required=False)],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "$ref": "#/components/schemas/MediaEditDispatchRunCreateRequest"
                                }
                            }
                        },
                    },
                    "responses": {"201": {"description": "Passive media-edit run created"}},
                },
                "get": {
                    "operationId": "listMediaEditDispatchRuns",
                    "responses": {"200": {"description": "Media-edit dispatch run metadata"}},
                },
            },
            "/api/v1/media-edit-dispatch-runs/{runId}": {
                "get": {
                    "operationId": "getMediaEditDispatchRun",
                    "responses": {"200": {"description": "Media-edit dispatch run metadata"}},
                }
            },
            "/api/v1/media-edit-dispatch-runs/{runId}/claim": {
                "post": {
                    "operationId": "claimMediaEditDispatchBatch",
                    "parameters": [idempotency_header(required=True)],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/DispatchBatchClaimRequest"}
                            }
                        },
                    },
                    "responses": {
                        "200": {
                            "description": "Claimed media-edit batch",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "$ref": "#/components/schemas/MediaEditDispatchBatchClaimResponse"
                                    }
                                }
                            },
                        }
                    },
                }
            },
            "/api/v1/media-edit-dispatch-batches/{batchId}/renew": {
                "post": {
                    "operationId": "renewMediaEditDispatchBatch",
                    "parameters": [idempotency_header(required=False)],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/DispatchBatchRenewRequest"}
                            }
                        },
                    },
                    "responses": {"200": {"description": "Lease renewed"}},
                }
            },
            "/api/v1/media-edit-dispatch-batches/{batchId}/release": {
                "post": {
                    "operationId": "releaseMediaEditDispatchBatch",
                    "parameters": [idempotency_header(required=False)],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "$ref": "#/components/schemas/DispatchBatchReleaseRequest"
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Batch returned to ready"}},
                }
            },
            "/api/v1/media-edit-dispatch-batches/{batchId}/submit": {
                "post": {
                    "operationId": "submitMediaEditDispatchBatch",
                    "parameters": [idempotency_header(required=True)],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "$ref": "#/components/schemas/MediaEditDispatchBatchSubmitRequest"
                                }
                            }
                        },
                    },
                    "responses": {
                        "200": {
                            "description": "Media-edit batch accepted",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "$ref": "#/components/schemas/MediaEditDispatchBatchSubmitResponse"
                                    }
                                }
                            },
                        },
                        "202": {
                            "description": "Batch accepted; finalization continues",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "$ref": "#/components/schemas/MediaEditDispatchBatchSubmitResponse"
                                    }
                                }
                            },
                        },
                    },
                }
            },
            "/api/v1/defaults/{section}": {
                "get": operation("getGlobalDefaults", "Built-in and configured global defaults")
            },
            "/api/v1/services/tts": {
                "get": {
                    "operationId": "listTtsServices",
                    "description": "TTS readiness and catalogues",
                    "parameters": [
                        {
                            "name": "view",
                            "in": "query",
                            "required": False,
                            "description": (
                                "Full catalogue (default, legacy shape) or the "
                                "slim compact projection for the session view."
                            ),
                            "schema": {
                                "type": "string",
                                "enum": ["full", "compact"],
                                "default": "full",
                            },
                        },
                        {
                            "name": "refresh",
                            "in": "query",
                            "required": False,
                            "description": "Probe providers and enrich catalogues.",
                            "schema": {"type": "boolean", "default": False},
                        },
                        {
                            "name": "include_profiles",
                            "in": "query",
                            "required": False,
                            "description": "Include the provider profiles in the full view.",
                            "schema": {"type": "boolean", "default": True},
                        },
                        {
                            "name": "service_id",
                            "in": "query",
                            "required": False,
                            "description": (
                                "Restrict the payload to one service "
                                "(id or name, mutually exclusive with services)."
                            ),
                            "schema": {"type": "string", "maxLength": 64},
                        },
                        {
                            "name": "services",
                            "in": "query",
                            "required": False,
                            "description": (
                                "Comma-separated service ids or names "
                                "(at most 20, mutually exclusive with service_id)."
                            ),
                            "schema": {"type": "string", "maxLength": 1300},
                        },
                    ],
                    "responses": {
                        "200": {"description": "TTS readiness and catalogues"},
                        "404": {"description": "Unknown TTS service selected"},
                        "422": {"description": "Invalid catalogue view or filter"},
                    },
                }
            },
            "/api/v1/services/tts/{serviceId}": {
                "get": {
                    "operationId": "getTtsServiceDetail",
                    "description": (
                        "Full catalogue entry for one selected TTS service, "
                        "identical to its full-collection entry."
                    ),
                    "parameters": [
                        {
                            "name": "serviceId",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string", "maxLength": 64},
                        },
                        {
                            "name": "refresh",
                            "in": "query",
                            "required": False,
                            "description": "Probe the provider and enrich its catalogue.",
                            "schema": {"type": "boolean", "default": False},
                        },
                        {
                            "name": "model",
                            "in": "query",
                            "required": False,
                            "description": (
                                "Restrict heavy per-model maps to one chosen "
                                "model (mutually exclusive with models)."
                            ),
                            "schema": {"type": "string", "maxLength": 256},
                        },
                        {
                            "name": "models",
                            "in": "query",
                            "required": False,
                            "description": (
                                "Comma-separated chosen models for the heavy "
                                "per-model maps (at most 20, mutually "
                                "exclusive with model)."
                            ),
                            "schema": {"type": "string", "maxLength": 5200},
                        },
                    ],
                    "responses": {
                        "200": {"description": "Selected TTS service detail"},
                        "404": {"description": "Unknown TTS service or model"},
                        "422": {"description": "Invalid service id or model filter"},
                    },
                }
            },
            "/api/v1/services/audio-cpp/catalogue": {
                "get": {
                    "operationId": "listAudioCppCatalogue",
                    "parameters": [
                        {
                            "name": name,
                            "in": "query",
                            "required": False,
                            "schema": {
                                "type": "string",
                                "maxLength": 160,
                                "default": "",
                            },
                        }
                        for name in (
                            "category",
                            "family",
                            "query",
                            "language",
                            "capability",
                        )
                    ]
                    + [
                        {
                            "name": "commercial_use",
                            "in": "query",
                            "required": False,
                            "schema": {
                                "type": "string",
                                "enum": [
                                    "",
                                    "permitted",
                                    "noncommercial",
                                    "conditional",
                                    "unknown",
                                ],
                                "default": "",
                            },
                        },
                        {
                            "name": "recommended_only",
                            "in": "query",
                            "required": False,
                            "schema": {"type": "boolean", "default": False},
                        },
                        {
                            "name": "limit",
                            "in": "query",
                            "required": False,
                            "schema": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 100,
                                "default": 30,
                            },
                        },
                        {
                            "name": "offset",
                            "in": "query",
                            "required": False,
                            "schema": {
                                "type": "integer",
                                "minimum": 0,
                                "maximum": 10000,
                                "default": 0,
                            },
                        },
                    ],
                    "responses": {
                        "200": {
                            "description": "Versioned audio.cpp family and package catalogue",
                            "content": {"application/json": {"schema": {"type": "object"}}},
                        },
                        "422": {"description": "Invalid catalogue filters"},
                    },
                }
            },
            "/api/v1/services/models/catalogue": {
                "get": {
                    "operationId": "listModelCatalogue",
                    "description": (
                        "Static model catalogue across local and external TTS providers."
                    ),
                    "parameters": [
                        {
                            "name": name,
                            "in": "query",
                            "required": False,
                            "schema": {
                                "type": "string",
                                "maxLength": 160,
                                "default": "",
                            },
                        }
                        for name in (
                            "category",
                            "family",
                            "query",
                            "language",
                            "capability",
                            "provider",
                        )
                    ]
                    + [
                        {
                            "name": "commercial_use",
                            "in": "query",
                            "required": False,
                            "schema": {
                                "type": "string",
                                "enum": [
                                    "",
                                    "permitted",
                                    "noncommercial",
                                    "conditional",
                                    "unknown",
                                ],
                                "default": "",
                            },
                        },
                        {
                            "name": "recommended_only",
                            "in": "query",
                            "required": False,
                            "schema": {"type": "boolean", "default": False},
                        },
                        {
                            "name": "limit",
                            "in": "query",
                            "required": False,
                            "schema": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 100,
                                "default": 30,
                            },
                        },
                        {
                            "name": "offset",
                            "in": "query",
                            "required": False,
                            "schema": {
                                "type": "integer",
                                "minimum": 0,
                                "maximum": 10000,
                                "default": 0,
                            },
                        },
                    ],
                    "responses": {
                        "200": {
                            "description": "Versioned provider-neutral model catalogue",
                            "content": {"application/json": {"schema": {"type": "object"}}},
                        },
                        "422": {"description": "Invalid catalogue filters"},
                    },
                }
            },
            "/api/v1/services/stt": {
                "get": operation("listSttServices", "Cloud STT profiles and configured connections")
            },
            "/api/v1/services/tts/xtts/models": {
                "get": {
                    "operationId": "listXttsModels",
                    "responses": {
                        "200": {
                            "description": "XTTS models and lifecycle metadata",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "required": [
                                            "object",
                                            "data",
                                            "lifecycle_supported",
                                        ],
                                        "properties": {
                                            "object": {"type": "string"},
                                            "data": {
                                                "type": "array",
                                                "items": {"$ref": "#/components/schemas/XttsModel"},
                                            },
                                            "lifecycle_supported": {"type": "boolean"},
                                            "compatibility": {"type": ["string", "null"]},
                                            "wrapper": {
                                                "type": ["object", "null"],
                                                "additionalProperties": {"type": "string"},
                                            },
                                        },
                                    }
                                }
                            },
                        }
                    },
                },
                "post": {
                    "operationId": "uploadXttsModel",
                    "description": (
                        "Install an XTTS model. A model is usually larger than one request "
                        "may be: send each file with the chunked upload, leave it "
                        "uncompleted and give the four upload IDs."
                    ),
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/XttsModelFromUploads"}
                            },
                            "multipart/form-data": {
                                "schema": {
                                    "type": "object",
                                    "required": ["model_id", "files"],
                                    "properties": {
                                        "model_id": {
                                            "type": "string",
                                            "minLength": 1,
                                            "maxLength": 512,
                                        },
                                        "files": {
                                            "type": "array",
                                            "minItems": 4,
                                            "maxItems": 4,
                                            "items": {
                                                "type": "string",
                                                "format": "binary",
                                            },
                                        },
                                    },
                                }
                            },
                        },
                    },
                    "responses": {
                        "201": {
                            "description": "XTTS model uploaded and installed",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "required": [
                                            "id",
                                            "object",
                                            "owned_by",
                                            "bytes",
                                        ],
                                        "properties": {
                                            "id": {"type": "string"},
                                            "object": {"type": "string"},
                                            "owned_by": {"type": "string"},
                                            "bytes": {"type": "integer", "minimum": 0},
                                        },
                                    }
                                }
                            },
                        }
                    },
                },
            },
            "/api/v1/services/tts/xtts/models/{modelId}": {
                "delete": {
                    "operationId": "deleteXttsModel",
                    "parameters": [
                        {
                            "name": "modelId",
                            "in": "path",
                            "required": True,
                            "schema": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": 512,
                            },
                        }
                    ],
                    "responses": {
                        "200": {
                            "description": "XTTS model removed",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "required": [
                                            "id",
                                            "object",
                                            "deleted",
                                            "evicted",
                                        ],
                                        "properties": {
                                            "id": {"type": "string"},
                                            "object": {"type": "string"},
                                            "deleted": {"type": "boolean"},
                                            "evicted": {"type": "boolean"},
                                        },
                                    }
                                }
                            },
                        }
                    },
                }
            },
            "/api/v1/services/tts/discover": {
                "post": operation(
                    "discoverTtsService",
                    "Discovered endpoint",
                    "TtsEndpointDiscoveryRequest",
                )
            },
            "/api/v1/services/tts/discover/sample": {
                "post": {
                    "operationId": "ttsServiceDiscoverSample",
                    "description": (
                        "Speak a trial sentence through a discovered custom speech service "
                        "without saving it."
                    ),
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/TtsDiscoverSampleRequest"}
                            }
                        },
                    },
                    "responses": {
                        "200": {
                            "description": "Speech sample audio",
                            "content": {
                                media_type: {"schema": {"type": "string", "format": "binary"}}
                                for media_type in (
                                    "audio/wav",
                                    "audio/mpeg",
                                    "audio/ogg",
                                    "audio/flac",
                                )
                            },
                        },
                        "403": {
                            "description": (
                                "Current Administrator, workspace authority and all scopes required"
                            )
                        },
                        "422": {"description": "Invalid sample request"},
                        "502": {
                            "description": (
                                "speech_sample_failed: the service refused the sample "
                                "or returned no audio"
                            )
                        },
                    },
                }
            },
            "/api/v1/services/tts/{serviceId}/preview": {
                "post": operation(
                    "previewTtsVoice",
                    "Voice preview queued",
                    "TtsVoicePreviewRequest",
                    "202",
                )
            },
            "/api/v1/manager/status": {
                "get": operation("getManagerStatus", "Local manager availability and status")
            },
            "/api/v1/manager/components": {
                "get": operation("listManagerComponents", "Manager component inventory")
            },
            "/api/v1/manager/doctor": {
                "get": operation("getManagerDoctorReport", "Non-mutating host diagnostics")
            },
            "/api/v1/manager/services": {
                "get": operation("listManagerServices", "Manager service inventory")
            },
            "/api/v1/manager/updates": {
                "get": operation("getManagerUpdates", "Whether something newer is available")
            },
            "/api/v1/manager/releases": {
                "get": operation(
                    "listManagerReleases",
                    "Accepted product releases and activation slots",
                )
            },
            "/api/v1/manager/releases/plans": {
                "post": operation(
                    "createManagerReleasePlan",
                    "Immutable signed product release plan",
                    "ManagerReleasePlanRequest",
                    "201",
                )
            },
            "/api/v1/manager/plans": {
                "post": operation(
                    "createManagerPlan",
                    "Immutable manager plan",
                    "ManagerPlanRequest",
                    "201",
                )
            },
            "/api/v1/manager/operations": {
                "get": operation("listManagerOperations", "Durable manager operations"),
                "post": operation(
                    "submitManagerOperation",
                    "Manager operation accepted",
                    "ManagerOperationRequest",
                    "202",
                ),
            },
            "/api/v1/manager/operations/{operationId}": {
                "get": operation("getManagerOperation", "Durable manager operation")
            },
            "/api/v1/manager/operations/{operationId}/tasks": {
                "get": operation("listManagerOperationTasks", "Durable manager operation tasks")
            },
            "/api/v1/manager/operations/{operationId}/cancel": {
                "post": operation("cancelManagerOperation", "Safe cancellation requested")
            },
            "/api/v1/manager/runtime/{action}": {
                "post": operation(
                    "controlManagerRuntime",
                    "Managed runtime action completed",
                    "ManagerRuntimeRequest",
                )
            },
            "/api/v1/manager/logs": {
                "get": operation("getManagerLogs", "Bounded managed-service log tail")
            },
            "/api/v1/credential-backends": {
                "get": operation(
                    "listCredentialBackends",
                    "Credential storage capabilities and guidance",
                )
            },
            "/api/v1/credentials": {
                "get": operation("listCredentials", "Write-only auxiliary credential status")
            },
            "/api/v1/credentials/{credentialId}": {
                "put": operation("putCredential", "Auxiliary credential saved", "CredentialUpdate")
            },
            "/api/v1/generation-operations/{operationId}": {
                "get": operation(
                    "getGenerationOperation",
                    "Stable preparation/synthesis state with optional terminal audio coverage",
                ),
            },
            "/api/v1/generation-runs/{runId}/coverage": {
                "get": operation(
                    "getGenerationRunCoverage",
                    "Available selected audio and whole-plan readiness counts",
                ),
            },
            "/api/v1/pronunciations": {
                "get": operation("listPronunciations", "Reviewable pronunciation library"),
                "post": operation(
                    "createPronunciation",
                    "Pronunciation created",
                    "PronunciationCreate",
                    "201",
                ),
            },
            "/api/v1/pronunciations/{entryId}": {
                "patch": operation(
                    "updatePronunciation",
                    "Pronunciation updated",
                    "PronunciationUpdate",
                ),
                "delete": operation("deletePronunciation", "Pronunciation deleted", status="204"),
            },
            "/api/v1/sessions/{sessionId}/settings/{section}": {
                "get": operation(
                    "getSessionSettings",
                    "Effective settings, each key's origin, and inheritance",
                ),
                "put": operation(
                    "putSessionSettings",
                    "Replace session override; omitted fields are removed",
                    "SessionSettingsUpdate",
                ),
                "patch": operation(
                    "patchSessionSettings",
                    "Shallow-merge fields into the stored session override",
                    "SessionSettingsUpdate",
                ),
            },
            "/api/v1/sessions/{sessionId}/transcription-readiness": {
                "post": {
                    "operationId": "assessTranscriptionReadiness",
                    "summary": "Assess selected local transcription files",
                    "description": (
                        "Read-only file-presence assessment. A positive result does "
                        "not verify the native runtime or transcription quality."
                    ),
                    "x-required-scopes": ["app.read"],
                    "security": [
                        {"cookieAuth": []},
                        {"bearerToken": []},
                        {"nativeOAuth": ["app.read"]},
                    ],
                    "parameters": [
                        {
                            "name": "sessionId",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string", "format": "uuid"},
                        }
                    ],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["settings"],
                                    "additionalProperties": False,
                                    "properties": {
                                        "settings": {
                                            "type": "object",
                                            "additionalProperties": False,
                                            "description": (
                                                "Selection and toggle overrides only; "
                                                "credentials, cache roots, endpoints and "
                                                "executable paths are not accepted."
                                            ),
                                            "properties": {
                                                "stt_engine": {
                                                    "type": "string",
                                                    "enum": [
                                                        "auto",
                                                        "whisper",
                                                        "parakeet",
                                                        "moss",
                                                        "qwen3",
                                                        "azure_mai_transcribe_1_5",
                                                        "azure_mai_transcribe_2",
                                                        "azure_mai_transcribe_2_5",
                                                    ],
                                                },
                                                "stt_model_quantization": {
                                                    "type": "string",
                                                    "enum": ["f16", "q8_0", "q5_0", "q4_k"],
                                                },
                                                "stt_language": {"type": "string", "maxLength": 80},
                                                "stt_lid_backend": {
                                                    "type": "string",
                                                    "enum": [
                                                        "auto",
                                                        "whisper",
                                                        "ecapa",
                                                        "off",
                                                        "none",
                                                        "disabled",
                                                    ],
                                                },
                                                "crispasr_vad_enabled": {"type": "boolean"},
                                                "crispasr_vad_model": {
                                                    "type": "string",
                                                    "maxLength": 4096,
                                                },
                                                "moss_vad_enabled": {"type": "boolean"},
                                                "moss_ctc_alignment_enabled": {"type": "boolean"},
                                                "moss_ctc_aligner_model": {
                                                    "type": "string",
                                                    "maxLength": 4096,
                                                },
                                                "qwen_asr_model": {
                                                    "type": "string",
                                                    "enum": ["qwen3_asr_0_6b", "qwen3_asr_1_7b"],
                                                },
                                                "qwen_asr_chunk_mode": {
                                                    "type": "string",
                                                    "enum": ["auto", "fixed", "vad", "none"],
                                                },
                                            },
                                        }
                                    },
                                }
                            }
                        },
                    },
                    "responses": {
                        "200": {
                            "description": "Selected local model file readiness",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "required": [
                                            "schema_version",
                                            "scope",
                                            "status",
                                            "ready",
                                            "engine",
                                            "assets",
                                            "runtime_check_required",
                                        ],
                                        "properties": {
                                            "schema_version": {"type": "string", "const": "1"},
                                            "scope": {
                                                "type": "string",
                                                "const": "local_model_files",
                                            },
                                            "status": {
                                                "type": "string",
                                                "enum": [
                                                    "cached",
                                                    "missing",
                                                    "unresolved",
                                                    "not_required",
                                                    "will_download",
                                                ],
                                            },
                                            "ready": {"type": ["boolean", "null"]},
                                            "engine": {"type": "string"},
                                            "assets": {
                                                "type": "array",
                                                "items": {
                                                    "type": "object",
                                                    "required": [
                                                        "kind",
                                                        "id",
                                                        "status",
                                                        "verification",
                                                    ],
                                                    "properties": {
                                                        "kind": {"type": "string"},
                                                        "id": {"type": "string"},
                                                        "status": {"type": "string"},
                                                        "verification": {"type": "string"},
                                                        "download": {
                                                            "type": "string",
                                                            "enum": ["administrator_required"],
                                                            "description": "A missing model this caller's run may not download.",
                                                        },
                                                    },
                                                },
                                            },
                                            "runtime_check_required": {
                                                "type": "boolean",
                                                "const": True,
                                            },
                                        },
                                    }
                                }
                            },
                        },
                        "401": {"description": "Authentication required"},
                        "403": {"description": "Read permission denied"},
                        "404": {"description": "Session not found or not readable"},
                        "413": {"description": "Request exceeds 32 KiB"},
                        "422": {"description": "Invalid selection or request shape"},
                    },
                }
            },
            "/api/v1/sessions/{sessionId}/settings/resolve": {
                "post": operation("resolveSessionSettings", "Immutable effective settings snapshot")
            },
            "/api/v1/sessions/{sessionId}/outcome-plan": {
                "get": operation("getOutcomePlan", "Revisioned outcome plan"),
                "put": operation("putOutcomePlan", "Outcome plan saved", "OutcomePlanUpdate"),
            },
            "/api/v1/sources": {
                "get": {
                    **operation("listSourceAssets", "Reusable source library"),
                    "parameters": [
                        {
                            "name": "workspace_id",
                            "in": "query",
                            "schema": {"type": "string", "minLength": 1, "maxLength": 80},
                            "description": "Workspace library to read; defaults to the caller's personal workspace.",
                        },
                        {
                            "name": "view",
                            "in": "query",
                            "schema": {
                                "type": "string",
                                "enum": ["full", "compact"],
                                "default": "full",
                            },
                            "description": "Compact library cards omit stored metadata and filesystem paths.",
                        },
                        {
                            "name": "include_trashed",
                            "in": "query",
                            "schema": {"type": "boolean", "default": False},
                        },
                    ],
                }
            },
            "/api/v1/sources/{sourceAssetId}": {
                "patch": operation(
                    "updateSourceAsset", "Source asset updated", "SourceUpdateRequest"
                ),
                "delete": operation("trashSourceAsset", "Source asset moved to trash"),
            },
            "/api/v1/sources/{sourceAssetId}/restore": {
                "post": operation("restoreSourceAsset", "Source asset restored")
            },
            "/api/v1/sources/{sourceAssetId}/references": {
                "get": {
                    **operation(
                        "listSourceReferences",
                        "Paged project attachments, including historical and trashed references",
                    ),
                    "parameters": [
                        {
                            "name": "limit",
                            "in": "query",
                            "schema": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 100,
                                "default": 50,
                            },
                        },
                        {
                            "name": "offset",
                            "in": "query",
                            "schema": {"type": "integer", "minimum": 0, "default": 0},
                        },
                    ],
                }
            },
            "/api/v1/sessions/{sessionId}/sources": {
                "get": operation("listSessionSources", "Session source attachments"),
                "post": operation(
                    "attachSessionSource",
                    "Source attached",
                    "SourceAttachRequest",
                    "201",
                ),
            },
            "/api/v1/sessions/{sessionId}/sources/{attachmentId}": {
                "delete": operation("detachSessionSource", "Source detached", status="204")
            },
            "/api/v1/sessions/{sessionId}/documents": {
                "get": operation("listSessionDocuments", "Document and subtitle revisions")
            },
            "/api/v1/artifacts/{artifactId}/waveform": {
                "get": artifact_preview_operation(
                    "getArtifactWaveform", prepare=False, waveform=True
                ),
                "post": artifact_preview_operation(
                    "prepareArtifactWaveform", prepare=True, waveform=True
                ),
            },
            "/api/v1/artifacts/{artifactId}/audio-preview": {
                "get": artifact_preview_operation("getArtifactAudioPreview", prepare=False),
                "post": artifact_preview_operation("prepareArtifactAudioPreview", prepare=True),
            },
            "/api/v1/artifacts/{artifactId}/video-preview": {
                "get": artifact_preview_operation("getArtifactVideoPreview", prepare=False),
                "post": artifact_preview_operation("prepareArtifactVideoPreview", prepare=True),
            },
            "/api/v1/artifacts/{artifactId}/context": {
                "get": operation(
                    "getArtifactContext",
                    "Artifact lineage context for comparison",
                    status="200",
                )
            },
            "/api/v1/artifacts/{artifactId}/optimization-review": {
                "post": operation(
                    "saveOptimizationReview",
                    "Reviewed speech optimization artifact",
                    "OptimizationReviewRequest",
                    "201",
                )
            },
            "/api/v1/sessions/{sessionId}/generation-plan": {
                "post": operation(
                    "createGenerationPlan",
                    "Generation plan created",
                    "GenerationPlanCreate",
                    "201",
                )
            },
            "/api/v1/sessions/{sessionId}/generation-plan/topology": {
                "post": operation(
                    "reviseGenerationPlanTopology",
                    "Create an immutable generation-plan topology revision",
                    "GenerationPlanTopologyRequest",
                    "201",
                )
            },
            "/api/v1/sessions/{sessionId}/generation-segments": {
                "get": {
                    **operation(
                        "listGenerationSegments",
                        "Cursor-paginated generation segments",
                    ),
                    "parameters": [
                        {
                            "name": "generation_run_id",
                            "in": "query",
                            "required": False,
                            "schema": {"type": "string", "format": "uuid"},
                            "description": "Return the plan revision bound to this generation run.",
                        }
                    ],
                },
                "patch": operation(
                    "updateGenerationSegments",
                    "Generation segments updated atomically",
                    "GenerationSegmentBatchUpdate",
                ),
            },
            "/api/v1/generation-segments/{segmentId}": {
                "patch": operation(
                    "updateGenerationSegment",
                    "Generation segment updated",
                    "GenerationSegmentUpdate",
                )
            },
            "/api/v1/generation-segments/{segmentId}/takes/{takeId}/select": {
                "post": operation("selectGenerationTake", "Active audio take selected")
            },
            "/api/v1/sessions/{sessionId}/generation/summary": {
                "get": {
                    "operationId": "getGenerationSummary",
                    "summary": "Compact active-plan counts and generation activity",
                    "security": [
                        {"cookieAuth": []},
                        {"bearerToken": []},
                        {"nativeOAuth": ["app.read"]},
                    ],
                    "responses": {
                        "200": {
                            "description": "Snapshot of generation header status without histories",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/GenerationSummary"},
                                }
                            },
                        },
                        "401": {"description": "Authentication required"},
                        "403": {"description": "Insufficient scope"},
                        "404": {"description": "Session not found"},
                    },
                },
            },
            "/api/v1/sessions/{sessionId}/generation-admissions": {
                "post": {
                    **operation(
                        "admitGenerationRun",
                        "Durable generation preparation queued",
                        "GenerationStartRequest",
                        "202",
                    ),
                    "parameters": [idempotency_header(required=True)],
                    "responses": {
                        "202": {
                            "description": "Stable preparation work handle; poll work and follow its child generation job.",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "$ref": "#/components/schemas/GenerationAdmissionReceipt"
                                    }
                                }
                            },
                        },
                        "409": {"description": "Inputs changed or retry identity conflicts."},
                    },
                },
            },
            "/api/v1/sessions/{sessionId}/generation-runs": {
                "get": {
                    **operation("listGenerationRuns", "Named generation runs"),
                    "parameters": [
                        {
                            "name": "view",
                            "in": "query",
                            "schema": {
                                "type": "string",
                                "enum": ["full", "compact"],
                                "default": "full",
                            },
                        }
                    ],
                },
                "post": {
                    **operation(
                        "startGenerationRun",
                        "Generation queued",
                        "GenerationStartRequest",
                        "202",
                    ),
                    "parameters": [
                        {
                            "name": "view",
                            "in": "query",
                            "schema": {
                                "type": "string",
                                "enum": ["full", "compact"],
                                "default": "full",
                            },
                        }
                    ],
                },
            },
            "/api/v1/sessions/{sessionId}/generation-runs/preview": {
                "post": operation(
                    "previewGenerationRun",
                    "Generation selection preview",
                    "GenerationStartRequest",
                    "200",
                ),
            },
            "/api/v1/generation-runs/{runId}": {
                "get": {
                    **operation("getGenerationRun", "Generation run by stable ID"),
                    "parameters": [
                        {
                            "name": "view",
                            "in": "query",
                            "schema": {
                                "type": "string",
                                "enum": ["full", "compact"],
                                "default": "full",
                            },
                        }
                    ],
                },
                "delete": operation("deleteGenerationRun", "Generation run deleted", status="204"),
            },
            "/api/v1/generation-runs/{runId}/pause": {
                "post": operation("pauseGenerationRun", "Safe pause requested", status="202")
            },
            "/api/v1/generation-runs/{runId}/repair-timing": {
                "post": {
                    "operationId": "repairGenerationTiming",
                    "summary": "Queue a timing preview or a timing repair for a completed voiceover",
                    "description": (
                        'With {"preview": true} queue one CPU-only '
                        "generation.repair-preview job whose result lists the "
                        "candidate blocks, the thresholds in force and the "
                        "estimated synthesis calls without staging or "
                        "synthesising anything. Otherwise queue one durable "
                        "generation.repair-existing job for a completed voiceover "
                        "on its active speech plan, using the repair thresholds "
                        "resolved at request time. The frozen automatic-pass "
                        "setting is not required; audio-version and second-pass "
                        "child runs are refused, except that a pass which accepted "
                        "a repair and then stopped is continued: from the block "
                        "after the last one it attempted, with the thresholds it "
                        "began with, whether the request names its root or the "
                        "child it accepted. A paused or still running voiceover "
                        "refuses the continuation. A new job returns 202, while an "
                        "eligible existing job returns 200 with reused_job=true. "
                        "Reusing the same Idempotency-Key replays the retained "
                        "receipt."
                    ),
                    "x-required-scopes": ["app.read", "app.run"],
                    "security": [
                        {"cookieAuth": []},
                        {"bearerToken": []},
                        {"nativeOAuth": ["app.read", "app.run"]},
                    ],
                    "requestBody": {
                        "required": False,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "$ref": "#/components/schemas/GenerationTimingRepairRequest"
                                }
                            }
                        },
                    },
                    "responses": {
                        "200": {
                            "description": (
                                "Existing eligible job reused (repair or a running "
                                "preview). A queued receipt is a frozen snapshot of "
                                "the admitting call; read the job or run for live "
                                "status."
                            ),
                            "headers": {
                                "Idempotency-Replayed": {
                                    "description": "True when replaying the retained response for this request key.",
                                    "schema": {"type": "string", "enum": ["true"]},
                                }
                            },
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "$ref": "#/components/schemas/GenerationTimingRepairReceipt"
                                    }
                                }
                            },
                        },
                        "202": {
                            "description": "Timing repair job queued",
                            "headers": {
                                "Idempotency-Replayed": {
                                    "description": "True when replaying the retained response for this request key.",
                                    "schema": {"type": "string", "enum": ["true"]},
                                }
                            },
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "$ref": "#/components/schemas/GenerationTimingRepairReceipt"
                                    }
                                }
                            },
                        },
                        "400": {"description": "An automation principal omitted Idempotency-Key"},
                        "401": {"description": "Authentication required"},
                        "403": {
                            "description": "Insufficient scope or current project RUN permission"
                        },
                        "404": {"description": "Generation run not found"},
                        "409": {
                            "description": (
                                "Generation is ineligible, a previous repair is still "
                                "stopping, or the retry identity conflicts"
                            )
                        },
                        "422": {"description": "A body parameter is invalid or unknown"},
                    },
                }
            },
            "/api/v1/generation-runs/{runId}/resume": {
                "post": operation("resumeGenerationRun", "Generation resumed", status="202")
            },
            "/api/v1/generation-runs/{runId}/cancel": {
                "post": operation("cancelGenerationRun", "Cancellation requested", status="202")
            },
            "/api/v1/sessions/{sessionId}/output-assemblies/latest": {
                "get": operation("getLatestOutputAssembly", "Latest output assembly")
            },
            "/api/v1/sessions/{sessionId}/output-assemblies": {
                "post": operation(
                    "createOutputAssembly",
                    "Output assembly queued",
                    "OutputAssemblyCreateRequest",
                    "202",
                )
            },
            "/api/v1/sessions/{sessionId}/output-mix-preview": {
                "post": operation(
                    "createOutputMixPreview",
                    "Soundtrack mix preview queued",
                    "OutputMixPreviewRequest",
                    "202",
                )
            },
            "/api/v1/sessions/{sessionId}/agent-runs": {
                "get": operation("listAgentRuns", "Auditable agent runs"),
                "post": operation(
                    "createAgentRun",
                    "Agentic cleaning queued",
                    "AgentRunCreateRequest",
                    "202",
                ),
            },
            "/api/v1/agent-runs/{runId}/steps": {
                "get": operation("listAgentSteps", "Auditable agent phase summaries")
            },
            "/api/v1/agent-runs/{runId}/resume": {
                "post": operation(
                    "resumeAgentRun",
                    "Resume an interrupted agentic operation from its durable checkpoint",
                    status="202",
                )
            },
            "/api/v1/agent-runs/{runId}/accept": {
                "post": operation("acceptAgentRun", "Cleaning result accepted")
            },
            "/api/v1/uploads/init": {
                "post": operation(
                    "initializeChunkUpload",
                    "Chunk upload initialized",
                    "ChunkUploadInitialize",
                    "201",
                )
            },
            "/api/v1/uploads/{uploadId}": {
                "get": operation("getChunkUpload", "Chunk upload status"),
                "delete": operation("cancelChunkUpload", "Chunk upload canceled", status="204"),
            },
            "/api/v1/uploads/{uploadId}/chunks/{index}": {
                "put": operation("putUploadChunk", "Chunk accepted")
            },
            "/api/v1/uploads/{uploadId}/complete": {
                "post": operation("completeChunkUpload", "Upload promoted", status="201")
            },
            "/api/v1/sessions/{sessionId}/restore": {
                "post": operation("restoreSession", "Session restored")
            },
            "/api/v1/sessions/{sessionId}/reindex": {
                "post": operation("reindexSession", "Reconciliation report")
            },
        }
    )

    idempotency_parameter = {
        "name": "Idempotency-Key",
        "in": "header",
        "required": True,
        "schema": {
            "type": "string",
            "minLength": 8,
            "maxLength": 200,
            "pattern": "^[A-Za-z0-9][A-Za-z0-9._:-]{7,199}$",
        },
    }
    revision_parameter = {
        "name": "If-Match",
        "in": "header",
        "required": True,
        "schema": {"type": "string"},
    }
    for path, method in (
        ("/api/v1/sessions", "post"),
        ("/api/v1/sessions/{sessionId}/forks", "post"),
        ("/api/v1/sessions/{sessionId}", "patch"),
        (
            "/api/v1/sessions/{sessionId}/settings/{section}",
            "put",
        ),
        (
            "/api/v1/sessions/{sessionId}/settings/{section}",
            "patch",
        ),
        ("/api/v1/sessions/{sessionId}/sources", "post"),
    ):
        parameters = paths[path][method].setdefault("parameters", [])
        if not any(item.get("name") == "Idempotency-Key" for item in parameters):
            parameters.append(dict(idempotency_parameter))

    # Browser writes remain compatible without a key, but automation clients
    # need one and every client benefits from safe retry semantics.
    for path, method in (
        ("/api/v1/sessions/{sessionId}/subtitles/{stage}/review", "post"),
        ("/api/v1/sessions/{sessionId}/subtitles/{stage}/passage-review", "post"),
        ("/api/v1/sessions/{sessionId}/subtitles/{stage}/rows", "post"),
        ("/api/v1/sessions/{sessionId}/subtitles/{stage}/layout", "post"),
        ("/api/v1/sessions/{sessionId}/subtitle-evidence", "post"),
        (
            "/api/v1/sessions/{sessionId}/subtitle-evidence/{evidenceId}/resolve",
            "post",
        ),
        ("/api/v1/generation-segments/{segmentId}", "patch"),
        ("/api/v1/sessions/{sessionId}/generation-segments", "patch"),
        ("/api/v1/generation-segments/{segmentId}/takes/{takeId}/select", "post"),
        ("/api/v1/sessions/{sessionId}/generation-runs", "post"),
        ("/api/v1/generation-runs/{runId}/repair-timing", "post"),
        ("/api/v1/sessions/{sessionId}/output-assemblies", "post"),
        ("/api/v1/sessions/{sessionId}/media-edit", "put"),
        ("/api/v1/sessions/{sessionId}/media-edit/prepare", "post"),
        ("/api/v1/sessions/{sessionId}/media-edit/boundary", "patch"),
        ("/api/v1/sessions/{sessionId}/media-edit/propose", "post"),
        ("/api/v1/sessions/{sessionId}/media-edit/render", "post"),
        ("/api/v1/sessions/{sessionId}/media-edit-dispatch-runs", "post"),
        ("/api/v1/media-edit-dispatch-runs/{runId}/claim", "post"),
        ("/api/v1/media-edit-dispatch-batches/{batchId}/renew", "post"),
        ("/api/v1/media-edit-dispatch-batches/{batchId}/release", "post"),
        ("/api/v1/media-edit-dispatch-batches/{batchId}/submit", "post"),
    ):
        parameters = paths[path][method].setdefault("parameters", [])
        if not any(item.get("name") == "Idempotency-Key" for item in parameters):
            parameters.append(idempotency_header(required=False))
    topology_parameters = paths["/api/v1/sessions/{sessionId}/generation-plan/topology"][
        "post"
    ].setdefault("parameters", [])
    if not any(item.get("name") == "Idempotency-Key" for item in topology_parameters):
        topology_parameters.append(dict(idempotency_parameter))
    if not any(item.get("name") == "view" for item in topology_parameters):
        topology_parameters.append(
            {
                "name": "view",
                "in": "query",
                "description": "When full, return the whole lineage and segment ID maps; default returns changed entries only.",
                "schema": {"type": "string", "enum": ["summary", "full"], "default": "summary"},
            }
        )
    for path, method in (
        (
            "/api/v1/sessions/{sessionId}/settings/{section}",
            "put",
        ),
        (
            "/api/v1/sessions/{sessionId}/settings/{section}",
            "patch",
        ),
        ("/api/v1/sessions/{sessionId}/sources", "post"),
        ("/api/v1/uploads/init", "post"),
        ("/api/v1/sessions/{sessionId}/generation-plan/topology", "post"),
    ):
        parameters = paths[path][method].setdefault("parameters", [])
        if not any(item.get("name") == "If-Match" for item in parameters):
            parameters.append(dict(revision_parameter))

    paths.update(workflow_improvements_paths())

    mcp_scoped_operations = (
        ("/api/v1/sessions/{sessionId}/generation-admissions", "post", "app.run"),
        ("/api/v1/generation-runs/{runId}", "get", "app.read"),
        ("/api/v1/system/identity", "get", "app.read"),
        ("/api/v1/parameter-definitions", "get", "app.read"),
        ("/api/v1/capabilities", "get", "app.read"),
        ("/api/v1/sessions", "get", "app.read"),
        ("/api/v1/sessions", "post", "app.write"),
        ("/api/v1/sessions/{sessionId}/assistant-work", "get", "app.read"),
        ("/api/v1/sessions/{sessionId}/dispatch-runs", "get", "app.read"),
        ("/api/v1/sessions/{sessionId}/dispatch-runs", "post", "app.run"),
        ("/api/v1/dispatch-runs/{runId}", "get", "app.read"),
        ("/api/v1/dispatch-runs/{runId}/claim", "post", "app.run"),
        ("/api/v1/dispatch-batches/{batchId}/renew", "post", "app.run"),
        ("/api/v1/dispatch-batches/{batchId}/release", "post", "app.run"),
        ("/api/v1/dispatch-batches/{batchId}/submit", "post", "app.run"),
        (
            "/api/v1/sessions/{sessionId}/subtitle-evidence",
            "get",
            "app.read",
        ),
        (
            "/api/v1/sessions/{sessionId}/subtitle-evidence",
            "post",
            "app.run",
        ),
        ("/api/v1/subtitle-evidence/{evidenceId}", "get", "app.read"),
        (
            "/api/v1/sessions/{sessionId}/subtitle-evidence/{evidenceId}/resolve",
            "post",
            "app.write",
        ),
        (
            "/api/v1/sessions/{sessionId}/source-cleaning-dispatch-runs",
            "get",
            "app.read",
        ),
        (
            "/api/v1/sessions/{sessionId}/source-cleaning-dispatch-runs",
            "post",
            "app.run",
        ),
        ("/api/v1/source-cleaning-dispatch-runs/{runId}", "get", "app.read"),
        (
            "/api/v1/source-cleaning-dispatch-runs/{runId}/claim",
            "post",
            "app.run",
        ),
        (
            "/api/v1/source-cleaning-dispatch-batches/{batchId}/renew",
            "post",
            "app.run",
        ),
        (
            "/api/v1/source-cleaning-dispatch-batches/{batchId}/release",
            "post",
            "app.run",
        ),
        (
            "/api/v1/source-cleaning-dispatch-batches/{batchId}/inspect",
            "post",
            "app.run",
        ),
        (
            "/api/v1/source-cleaning-dispatch-batches/{batchId}/submit",
            "post",
            "app.run",
        ),
        (
            "/api/v1/sessions/{sessionId}/speech-optimization-dispatch-runs",
            "get",
            "app.read",
        ),
        (
            "/api/v1/sessions/{sessionId}/speech-optimization-dispatch-runs",
            "post",
            "app.run",
        ),
        (
            "/api/v1/speech-optimization-dispatch-runs/{runId}",
            "get",
            "app.read",
        ),
        (
            "/api/v1/speech-optimization-dispatch-runs/{runId}/claim",
            "post",
            "app.run",
        ),
        (
            "/api/v1/speech-optimization-dispatch-batches/{batchId}/renew",
            "post",
            "app.run",
        ),
        (
            "/api/v1/speech-optimization-dispatch-batches/{batchId}/release",
            "post",
            "app.run",
        ),
        (
            "/api/v1/speech-optimization-dispatch-batches/{batchId}/submit",
            "post",
            "app.run",
        ),
        (
            "/api/v1/sessions/{sessionId}/media-edit-dispatch-runs",
            "get",
            "app.read",
        ),
        (
            "/api/v1/sessions/{sessionId}/media-edit-dispatch-runs",
            "post",
            "app.run",
        ),
        ("/api/v1/media-edit-dispatch-runs/{runId}", "get", "app.read"),
        ("/api/v1/media-edit-dispatch-runs/{runId}/claim", "post", "app.run"),
        (
            "/api/v1/media-edit-dispatch-batches/{batchId}/renew",
            "post",
            "app.run",
        ),
        (
            "/api/v1/media-edit-dispatch-batches/{batchId}/release",
            "post",
            "app.run",
        ),
        (
            "/api/v1/media-edit-dispatch-batches/{batchId}/submit",
            "post",
            "app.run",
        ),
        ("/api/v1/sessions/{sessionId}", "get", "app.read"),
        ("/api/v1/sessions/{sessionId}", "patch", "app.write"),
        ("/api/v1/sessions/{sessionId}/forks", "post", "app.write"),
        (
            "/api/v1/sessions/{sessionId}/workflow",
            "get",
            "app.read",
        ),
        ("/api/v1/sessions/{sessionId}/media-edit", "get", "app.read"),
        (
            "/api/v1/sessions/{sessionId}/media-edit/cuts",
            "get",
            "app.read",
        ),
        ("/api/v1/sessions/{sessionId}/media-edit", "put", "app.write"),
        (
            "/api/v1/sessions/{sessionId}/media-edit/boundary",
            "patch",
            "app.write",
        ),
        (
            "/api/v1/sessions/{sessionId}/media-edit/prepare",
            "post",
            "app.write",
        ),
        (
            "/api/v1/sessions/{sessionId}/media-edit/propose",
            "post",
            "app.run",
        ),
        (
            "/api/v1/sessions/{sessionId}/media-edit/render",
            "post",
            "app.run",
        ),
        (
            "/api/v1/sessions/{sessionId}/workflow-plans",
            "post",
            "app.run",
        ),
        (
            "/api/v1/workflow-plans/{planId}",
            "get",
            "app.read",
        ),
        (
            "/api/v1/workflow-plans/{planId}/execute",
            "post",
            "app.run",
        ),
        ("/api/v1/artifacts", "get", "app.read"),
        ("/api/v1/artifacts/{artifactId}/context", "get", "app.read"),
        ("/api/v1/artifacts/{artifactId}/content", "get", "app.read"),
        ("/api/v1/artifacts/{artifactId}/audio-preview", "get", "app.read"),
        (
            "/api/v1/sessions/{sessionId}/stages/{stageKey}/artifacts/{artifactId}",
            "delete",
            "app.write",
        ),
        ("/api/v1/providers", "get", "app.read"),
        ("/api/v1/services/stt", "get", "app.read"),
        ("/api/v1/services/tts", "get", "app.read"),
        ("/api/v1/services/tts/{serviceId}", "get", "app.read"),
        ("/api/v1/services/audio-cpp/catalogue", "get", "app.read"),
        ("/api/v1/services/models/catalogue", "get", "app.read"),
        ("/api/v1/voices", "get", "app.read"),
        (
            "/api/v1/sessions/{sessionId}/generation-runs",
            "get",
            "app.read",
        ),
        (
            "/api/v1/sessions/{sessionId}/generation-plan/topology",
            "post",
            "app.write",
        ),
        ("/api/v1/requests/{idempotencyKey}", "get", "app.read"),
        ("/api/v1/work", "get", "app.read"),
        ("/api/v1/work/{jobId}", "get", "app.read"),
        ("/api/v1/work/{jobId}/events", "get", "app.read"),
        ("/api/v1/work/{jobId}/cancel", "post", "app.cancel"),
        (
            "/api/v1/sessions/{sessionId}/settings/{section}",
            "get",
            "app.read",
        ),
        (
            "/api/v1/sessions/{sessionId}/settings/{section}",
            "put",
            "app.write",
        ),
        (
            "/api/v1/sessions/{sessionId}/settings/{section}",
            "patch",
            "app.write",
        ),
        ("/api/v1/sources", "get", "app.read"),
        ("/api/v1/sources/{sourceAssetId}/references", "get", "app.read"),
        ("/api/v1/automation/local-paths", "get", "app.admin"),
        ("/api/v1/automation/local-paths", "put", "app.admin"),
        ("/api/v1/uploads/init", "post", "app.write"),
        ("/api/v1/uploads/{uploadId}", "get", "app.read"),
        ("/api/v1/uploads/{uploadId}", "delete", "app.write"),
        ("/api/v1/uploads/{uploadId}/chunks/{index}", "put", "app.write"),
        ("/api/v1/uploads/{uploadId}/complete", "post", "app.write"),
        (
            "/api/v1/sessions/{sessionId}/sources",
            "post",
            "app.write",
        ),
        ("/api/v1/manager/status", "get", "manager.read"),
        ("/api/v1/manager/components", "get", "manager.read"),
        ("/api/v1/manager/doctor", "get", "manager.read"),
        ("/api/v1/manager/services", "get", "manager.read"),
        ("/api/v1/manager/updates", "get", "manager.read"),
        ("/api/v1/manager/releases", "get", "manager.read"),
        ("/api/v1/manager/plans", "post", "manager.read"),
        (
            "/api/v1/manager/operations",
            "post",
            "manager.mutate",
        ),
        (
            "/api/v1/manager/operations/{operationId}",
            "get",
            "manager.read",
        ),
        (
            "/api/v1/manager/operations/{operationId}/tasks",
            "get",
            "manager.read",
        ),
        (
            "/api/v1/manager/operations/{operationId}/cancel",
            "post",
            "manager.mutate",
        ),
        (
            "/api/v1/manager/runtime/{action}",
            "post",
            "manager.runtime",
        ),
    )
    for path, method, scope in mcp_scoped_operations:
        paths[path][method]["security"] = [
            {"cookieAuth": []},
            {"bearerToken": []},
            {"nativeOAuth": [scope]},
        ]

    for path, method, scopes in (
        ("/api/v1/sessions/{sessionId}/bundle", "post", ["app.read", "app.run"]),
        ("/api/v1/session-bundles/import", "post", ["app.read", "app.write", "app.run"]),
        ("/api/v1/sessions/{sessionId}/output-mix-preview", "post", ["app.read", "app.run"]),
        ("/api/v1/sessions/{sessionId}/agent-runs", "get", ["app.read"]),
        ("/api/v1/sessions/{sessionId}/agent-runs", "post", ["app.read", "app.run"]),
        ("/api/v1/agent-runs/{runId}/steps", "get", ["app.read"]),
        ("/api/v1/agent-runs/{runId}/resume", "post", ["app.read", "app.run"]),
        ("/api/v1/agent-runs/{runId}/accept", "post", ["app.read", "app.write"]),
    ):
        paths[path][method]["x-required-scopes"] = scopes
        paths[path][method]["security"] = [
            {"cookieAuth": []},
            {"bearerToken": []},
            {"nativeOAuth": scopes},
        ]

    mix_preview = paths["/api/v1/sessions/{sessionId}/output-mix-preview"]["post"]
    mix_preview["description"] = (
        "Queue a separate soundtrack mix preview with current project RUN authority and readable media inputs."
    )
    mix_preview["responses"].update(
        {
            "403": {"description": "Processing is not permitted"},
            "404": {"description": "Session or media input not found"},
            "409": {"description": "Mix preview is unavailable"},
        }
    )

    for path, scopes in (
        ("/api/v1/sessions/{sessionId}/subtitle-evidence", ["app.read", "app.run"]),
        (
            "/api/v1/sessions/{sessionId}/subtitle-evidence/{evidenceId}/resolve",
            ["app.read", "app.write"],
        ),
    ):
        paths[path]["post"]["x-required-scopes"] = scopes
        paths[path]["post"]["security"] = [
            {"cookieAuth": []},
            {"bearerToken": []},
            {"nativeOAuth": scopes},
        ]
    decision = paths["/api/v1/sessions/{sessionId}/subtitle-evidence/{evidenceId}/resolve"]["post"]
    decision["responses"]["428"] = {
        "description": "Latest evidence revision required in collaboration mode"
    }
    decision["description"] = (
        "Record an editorial decision with current project editing authority. New collaboration decisions require the latest record.revision token. Exact authorized retries replay their accepted result."
    )
    paths["/api/v1/subtitle-evidence/{evidenceId}"]["get"]["responses"]["200"]["description"] = (
        "Current authorized evidence and record.revision token for a later editorial decision."
    )

    for settings_path in ("/api/v1/defaults/{section}", "/api/v1/settings/{settingKey}"):
        for method, settings_operation in paths[settings_path].items():
            if method not in {"get", "put"}:
                continue
            settings_operation.setdefault("parameters", []).append(
                {
                    "name": "workspace_id",
                    "in": "query",
                    "required": False,
                    "description": "Authorized workspace for workspace settings; omission uses the caller's personal home. Installation keys reject this query.",
                    "schema": {"type": "string", "minLength": 1, "maxLength": 80},
                }
            )
            if settings_path == "/api/v1/defaults/{section}":
                settings_operation["parameters"].append(
                    {
                        "name": "session_id",
                        "in": "query",
                        "required": False,
                        "description": "Resolve this project's workspace with independent session and workspace reading authority.",
                        "schema": {"type": "string", "minLength": 1, "maxLength": 80},
                    }
                )
            scopes = ["app.read"] if method == "get" else ["app.read", "app.write"]
            settings_operation["x-required-scopes"] = scopes
            settings_operation["security"] = [
                {"cookieAuth": []},
                {"bearerToken": []},
                {"nativeOAuth": scopes},
            ]
            settings_operation["description"] = (
                "Workspace defaults are readable by Members and writable by Managers. "
                "Other workspace configuration requires management access; service credential "
                "writes additionally require app.credentials.write. Installation keys require "
                "an actual Administrator and app.admin, independently of workspace membership. "
                "Responses identify setting_scope and current can_manage authority."
            )

    provider_workspace_paths = (
        "/api/v1/providers",
        "/api/v1/providers/{providerId}",
        "/api/v1/providers/{providerId}/models",
        "/api/v1/providers/{providerId}/models/{modelId}",
        "/api/v1/providers/{providerId}/models/refresh",
        "/api/v1/providers/{providerId}/test",
        "/api/v1/credentials",
        "/api/v1/credentials/{credentialId}",
    )
    for provider_path in provider_workspace_paths:
        for method, provider_operation in paths[provider_path].items():
            if method not in {"get", "post", "patch", "put", "delete"}:
                continue
            provider_operation.setdefault("parameters", []).append(
                {
                    "name": "workspace_id",
                    "in": "query",
                    "required": False,
                    "description": "Authorized active workspace; omitted scope uses the caller's personal workspace.",
                    "schema": {"type": "string", "minLength": 1, "maxLength": 80},
                }
            )
            if method == "get" and provider_path in {
                "/api/v1/providers",
                "/api/v1/providers/{providerId}/models",
            }:
                provider_operation["parameters"].append(
                    {
                        "name": "session_id",
                        "in": "query",
                        "required": False,
                        "description": "Select the session's workspace catalogue with independent current session and workspace reading authority.",
                        "schema": {"type": "string", "minLength": 1, "maxLength": 80},
                    }
                )
            scopes = (
                ["app.read"]
                if method == "get"
                else ["app.read", "app.write", "app.credentials.write"]
            )
            if provider_path.endswith(("/test", "/models/refresh")):
                scopes.append("app.run")
            provider_operation["x-required-scopes"] = scopes
            provider_operation["security"] = [
                {"cookieAuth": []},
                {"bearerToken": []},
                {"nativeOAuth": scopes},
            ]

    paths.update(account_paths())
    paths.update(assistant_paths())
    paths.update(workspace_paths())
    paths.update(project_copy_paths())
    for plan_path, method in (
        ("/api/v1/sessions/{sessionId}/workflow-plans", "post"),
        ("/api/v1/workflow-plans/{planId}/execute", "post"),
    ):
        paths[plan_path][method]["x-required-scopes"] = ["app.read", "app.run"]
    paths["/api/v1/sessions"]["get"].setdefault("parameters", []).append(
        {
            "name": "workspace_id",
            "in": "query",
            "required": False,
            "description": "Filter sessions visible to this credential by workspace.",
            "schema": {"type": "string", "minLength": 1, "maxLength": 80},
        }
    )
    for credential_path in (
        "/api/v1/auth/tokens",
        "/api/v1/auth/tokens/{tokenId}",
        "/api/v1/auth/automation-clients",
        "/api/v1/auth/automation-clients/{clientId}",
    ):
        for method, credential_operation in paths.get(credential_path, {}).items():
            if method not in {"get", "post", "delete"}:
                continue
            scope = "app.credentials.read" if method == "get" else "app.credentials.write"
            if credential_path == "/api/v1/auth/automation-clients" and method == "post":
                scope = "app.admin"
            credential_operation["security"] = [
                {"cookieAuth": []},
                {"bearerToken": []},
                {"nativeOAuth": [scope]},
            ]

    paths.update(transcription_paths())
    paths.update(repair_batch_paths())
    paths.update(session_flow_paths())
    paths.update(translation_project_paths())
    paths.update(project_folder_paths())
    paths.update(project_sharing_paths())
    paths.update(public_link_paths())
    paths.update(project_operation_paths())
    paths.update(project_export_bundle_paths())
    paths.update(performance_paths())
    paths.update(session_purge_paths())
    paths.update(library_file_paths())
    paths.update(library_paths())
    paths.update(running_work_paths())
    paths.update(project_space_paths())
    paths.update(session_purge_job_paths())
    paths.update(comparison_export_paths())
    paths.update(generation_control_paths())
    paths.update(generation_recast_paths())
    paths.update(export_audio_paths())
    paths.update(audiobook_paths())
    paths.update(speech_selection_paths())
    paths.update(sound_paths())
    paths["/api/v1/sessions/{sessionId}/speech-plan/selection-context"] = {
        "post": {
            **operation(
                "getSpeechSelectionContext",
                "Current selected-text directions and compilation preview.",
                "SpeechSelectionContextRequest",
            ),
            "security": [
                {"cookieAuth": []},
                {"bearerToken": []},
                {"nativeOAuth": ["app.read"]},
            ],
            "parameters": [
                {
                    "name": "sessionId",
                    "in": "path",
                    "required": True,
                    "schema": {"type": "string", "format": "uuid"},
                }
            ],
        },
    }
    paths.update(voice_catalog_paths())
    extend_voice_lifecycle_paths(paths)
    google_voice_design = operation(
        "designGoogleVoice",
        "Google voice creation queued",
        "GoogleVoiceDesignCreate",
        "202",
    )
    google_voice_design["parameters"] = [idempotency_header(required=True)]
    google_voice_design["parameters"][0]["description"] = (
        "Required for every caller. Reuse the same key and identical body to "
        "receive the original job and voice."
    )
    google_voice_design["parameters"].append(
        {
            "name": "workspace_id",
            "in": "query",
            "required": False,
            "description": "Targets the caller's personal workspace when omitted; current workspace content and run rights are required.",
            "schema": {"type": "string", "minLength": 1, "maxLength": 80},
        }
    )
    google_voice_design["security"] = [
        {"cookieAuth": []},
        {"bearerToken": []},
        {"nativeOAuth": ["app.read", "app.write", "app.run"]},
    ]
    google_voice_design["x-required-scopes"] = ["app.read", "app.write", "app.run"]
    google_voice_design["responses"]["409"] = {
        "description": "Idempotency conflict or duplicate local voice name"
    }
    google_voice_design["responses"]["422"] = {
        "description": "Invalid request or unavailable Google voice configuration"
    }
    paths["/api/v1/voices/design/google"] = {"post": google_voice_design}
    paths["/api/v1/services/tts/{serviceId}/preview"]["post"].setdefault("parameters", []).append(
        {
            "name": "workspace_id",
            "in": "query",
            "required": False,
            "description": "Workspace for this audition. Omit to use the caller's own workspace. Members can audition approved workspace services.",
            "schema": {"type": "string", "minLength": 1, "maxLength": 80},
        }
    )
    paths["/api/v1/services/tts/{serviceId}/preview"]["post"]["security"] = [
        {"cookieAuth": []},
        {"bearerToken": []},
        {"nativeOAuth": ["app.read", "app.write", "app.run"]},
    ]
    paths["/api/v1/services/tts/{serviceId}/preview"]["post"]["x-required-scopes"] = [
        "app.read",
        "app.write",
        "app.run",
    ]
    paths["/api/v1/services/tts/{serviceId}/preview"]["post"]["description"] = (
        "Queue an audition in the caller's workspace. A managed voice_id selects "
        "the exact library voice. Linked audio.cpp samples are retained before "
        "queueing so later library changes do not change that audition."
    )
    # Subtitle-first media and immutable speech-plan review operations.
    extra_operations = [
        (
            "/api/v1/sessions/{sessionId}/sources/adopt-subtitles",
            "post",
            "adoptSubtitleSource",
            "SourceAttachRequest",
            "201",
        ),
        (
            "/api/v1/sessions/{sessionId}/sources/align-subtitles",
            "post",
            "alignSubtitleSource",
            "SubtitleAlignRequest",
            "202",
        ),
        (
            "/api/v1/sessions/{sessionId}/generation-plan/revisions",
            "get",
            "listSpeechPlanRevisions",
            None,
            "200",
        ),
        (
            "/api/v1/sessions/{sessionId}/generation-plan/revisions/{revisionId}",
            "get",
            "getSpeechPlanRevision",
            None,
            "200",
        ),
        (
            "/api/v1/sessions/{sessionId}/generation-plan/topology/batch",
            "post",
            "reviseGenerationPlanTopologyBatch",
            "GenerationPlanBatchRequest",
            "201",
        ),
    ]
    for path, method, name, schema, status in extra_operations:
        definition = operation(name, name, schema, status)
        definition["security"] = [
            {"cookieAuth": []},
            {"bearerToken": []},
            {"nativeOAuth": ["app.read" if method == "get" else "app.write"]},
        ]
        if name == "alignSubtitleSource":
            definition["security"][-1]["nativeOAuth"] = ["app.read", "app.write", "app.run"]
        paths.setdefault(path, {})[method] = definition
    adoption = paths["/api/v1/sessions/{sessionId}/sources/adopt-subtitles"]["post"]
    adoption["parameters"] = [
        {
            "name": "If-Match",
            "in": "header",
            "required": False,
            "description": (
                "Optional current session revision. Missing or empty headers omit the "
                "precondition; malformed values return 422 and stale revisions return 409."
            ),
            "schema": {"type": "string"},
        }
    ]
    adoption["responses"] = {
        status: {"description": description}
        for status, description in (
            ("200", "An existing imported subtitle revision was reused."),
            ("201", "A subtitle transcription revision was imported."),
            ("404", "Attach this subtitle source as the session's primary source first."),
            ("409", "The session revision changed before adoption."),
            ("422", "The subtitle source, role or If-Match value is invalid."),
        )
    }
    for status in ("200", "201"):
        adoption["responses"][status]["headers"] = {
            "ETag": {
                "description": "The current session revision after adoption or reuse.",
                "schema": {"type": "string"},
            }
        }
    passage_operations = [
        (
            "/api/v1/sessions/{sessionId}/sources/{artifactId}/passages",
            "get",
            "getSourcePassages",
            None,
            "200",
            "app.read",
            False,
        ),
        (
            "/api/v1/sessions/{sessionId}/sources/{artifactId}/passages/preview",
            "post",
            "previewSourcePassages",
            "SourcePassagePreviewRequest",
            "200",
            "app.read",
            False,
        ),
        (
            "/api/v1/sessions/{sessionId}/sources/{artifactId}/passages/rebuild",
            "post",
            "rebuildSourcePassages",
            "SourcePassageRebuildRequest",
            "201",
            "app.run",
            True,
        ),
    ]
    for path, method, name, schema, status, scope, idempotent in passage_operations:
        definition = operation(name, name, schema, status)
        definition["security"] = [{"cookieAuth": []}, {"bearerToken": []}, {"nativeOAuth": [scope]}]
        if idempotent:
            definition["parameters"] = [idempotency_header(required=False)]
        paths.setdefault(path, {})[method] = definition
    batch = paths["/api/v1/sessions/{sessionId}/generation-plan/topology/batch"]["post"]
    batch["parameters"] = [
        {"name": name, "in": "header", "required": True, "schema": {"type": "string"}}
        for name in ("If-Match", "Idempotency-Key")
    ]
    batch["parameters"].append(
        {
            "name": "view",
            "in": "query",
            "description": "When full, return the whole lineage and segment ID maps; default returns changed entries only.",
            "schema": {"type": "string", "enum": ["summary", "full"], "default": "summary"},
        }
    )
    history = paths["/api/v1/sessions/{sessionId}/generation-plan/revisions"]["get"]
    history["parameters"] = [
        {
            "name": "limit",
            "in": "query",
            "schema": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
        },
        {
            "name": "before_revision_number",
            "in": "query",
            "schema": {"type": "integer", "minimum": 1},
        },
        {
            "name": "summary",
            "in": "query",
            "description": "Accepted for older clients and ignored: the list is always short, with null reuse counts and audio_reuse_checked=false; use the single-revision detail for reuse counts.",
            "schema": {"type": "boolean", "default": False},
        },
        {
            "name": "generation_run_id",
            "in": "query",
            "description": "Count reuse against this run's frozen settings snapshot, the same basis its segment rows use. Without it the session's current settings are the basis; reuse_basis names the one used.",
            "schema": {"type": "string", "minLength": 1, "maxLength": 80},
        },
    ]
    plan_status = paths["/api/v1/sessions/{sessionId}/generation-plan/status"]["get"]
    plan_status.setdefault("parameters", []).append(
        {
            "name": "summary",
            "in": "query",
            "description": "When true, the embedded plan history skips audio-reuse inspection and undo-guard evaluation. Default full preserves the legacy payload.",
            "schema": {"type": "boolean", "default": False},
        },
    )
    inspection = paths["/api/v1/sessions/{sessionId}/generation-segments"]["get"]
    inspection["parameters"].extend(
        [
            {
                "name": "audio_version_side",
                "in": "query",
                "description": "Choose the exact before or after take map of a recast run.",
                "schema": {"type": "string", "enum": ["before", "after"], "default": "after"},
            },
            {
                "name": "take_history",
                "in": "query",
                "description": "Return all take history or only the selected take for each segment. Default full preserves the legacy response.",
                "schema": {"type": "string", "enum": ["selected", "full"], "default": "full"},
            },
            {
                "name": "q",
                "in": "query",
                "description": "Literal search across the complete selected speech plan. Matching items include original-text UTF-16 search_matches offsets.",
                "schema": {"type": "string", "maxLength": 4000},
            },
            {"name": "match_case", "in": "query", "schema": {"type": "boolean", "default": False}},
            {"name": "whole_word", "in": "query", "schema": {"type": "boolean", "default": False}},
            {
                "name": "text_field",
                "in": "query",
                "description": "Spoken text uses optimized_text when present, otherwise text.",
                "schema": {"type": "string", "enum": ["text", "spoken"], "default": "text"},
            },
            {
                "name": "boundary_flags",
                "in": "query",
                "description": "Filter nonremoved speech blocks by boundary-risk flags.",
                "schema": {"type": "boolean"},
            },
            {
                "name": "operation",
                "in": "query",
                "description": "summary leaves out each top-level operation_json value whose compact JSON exceeds 4 KB (such as a restore's per-segment mapping and lineage) and names those keys in operation_json_omitted; full returns the whole operation_json.",
                "schema": {"type": "string", "enum": ["summary", "full"], "default": "summary"},
            },
        ]
    )
    inspection["parameters"].append(
        {
            "name": "segment_ids",
            "in": "query",
            "style": "form",
            "explode": False,
            "schema": {
                "type": "array",
                "minItems": 1,
                "maxItems": 100,
                "uniqueItems": True,
                "items": {"type": "string"},
            },
        }
    )
    for parameter in inspection["parameters"]:
        if parameter["name"] == "fields":
            parameter.update(
                style="form",
                explode=False,
                schema={
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 40,
                    "items": {"type": "string", "enum": sorted(PROJECTABLE_SEGMENT_FIELDS)},
                },
            )
        elif parameter["name"] == "view":
            parameter["schema"] = {
                "type": "string",
                "enum": ["full", "compact", "provenance"],
                "default": "full",
            }
    paths["/api/v1/sessions/{sessionId}/generation-runs"]["get"]["parameters"].extend(
        [
            {
                "name": "generation_run_id",
                "in": "query",
                "schema": {"type": "string"},
                "description": "Look up one run owned by this session.",
            },
            {
                "name": "limit",
                "in": "query",
                "schema": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            {
                "name": "include_repairs",
                "in": "query",
                "schema": {"type": "boolean", "default": True},
            },
        ]
    )
    inspection["parameters"].extend(
        [
            {"name": name, "in": "query", "required": False, "schema": {"type": kind}}
            for name, kind in (
                ("plan_revision_id", "string"),
                ("view", "string"),
                ("fields", "string"),
                ("cursor", "integer"),
                ("limit", "integer"),
                ("end_ordinal", "integer"),
                ("around_ordinal", "integer"),
                ("source_cue_id", "string"),
                ("radius", "integer"),
            )
        ]
    )
    # An edit names the plan revision it is made through, as the list read does,
    # so a view of a historical revision cannot write to the current plan.
    for path in (
        "/api/v1/generation-segments/{segmentId}",
        "/api/v1/sessions/{sessionId}/generation-segments",
    ):
        parameters = paths[path]["patch"].setdefault("parameters", [])
        if not any(item.get("name") == "plan_revision_id" for item in parameters):
            parameters.append(
                {
                    "name": "plan_revision_id",
                    "in": "query",
                    "required": False,
                    "schema": {"type": "string", "minLength": 1},
                    "description": (
                        "The speech-plan revision these edits are made through. "
                        "An edit whose block is not in that revision is refused."
                    ),
                }
            )
    paths["/api/v1/sessions/{sessionId}/generation-segments"]["patch"]["responses"]["200"][
        "headers"
    ] = {
        "Idempotency-Replayed": {
            "description": "True when returning the retained response for this request key.",
            "schema": {"type": "string", "enum": ["true"]},
        },
    }
    paths["/api/v1/services/tts/{serviceId}/preview"]["post"]["responses"]["202"]["content"] = {
        "application/json": {
            "schema": {
                "type": "object",
                "additionalProperties": True,
                "properties": {
                    "workspace_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 80,
                        "description": "Owning workspace for a new audition; an older retained solo receipt may omit it.",
                    },
                    "preview": {
                        "type": "object",
                        "required": ["directions"],
                        "properties": {
                            "directions": {
                                "type": "object",
                                "required": ["source", "present"],
                                "properties": {
                                    "source": {
                                        "type": "string",
                                        "enum": ["inherited", "custom", "cleared"],
                                    },
                                    "present": {"type": "boolean"},
                                },
                            },
                        },
                    },
                },
            },
        },
    }
    privileged_model_operations = {
        ("/api/v1/rvc/models", "post"): ("app.read", "app.write"),
        ("/api/v1/services/tts/xtts/models", "post"): ("app.write",),
        ("/api/v1/services/tts/xtts/models/{modelId}", "delete"): ("app.write",),
    }
    for path, path_item in paths.items():
        for method, definition in path_item.items():
            if method not in {"get", "post", "put", "patch", "delete"}:
                continue
            scopes = privileged_model_operations.get((path, method))
            if path.startswith("/api/v1/manager/") and method != "get":
                scopes = (
                    "manager.read"
                    if path.endswith("/plans")
                    else "manager.runtime"
                    if "/runtime/" in path
                    else "manager.mutate",
                )
            if scopes is None:
                continue
            definition["x-required-role"] = "administrator"
            definition["x-required-scopes"] = ["app.admin", *scopes]
            definition["security"] = [
                {"cookieAuth": []},
                {"bearerToken": []},
                {"nativeOAuth": ["app.admin", *scopes]},
            ]
            definition.setdefault("responses", {}).setdefault(
                "403",
                {
                    "description": (
                        "Current Administrator and both delegated scopes required"
                        if len(scopes) == 1
                        else "Current Administrator and delegated scopes required"
                    )
                },
            )

    for path in (
        "/api/v1/rvc/models",
        "/api/v1/rvc/convert",
    ):
        for method, definition in paths[path].items():
            if method in {"get", "post"}:
                definition["x-workspace-scope"] = "original-personal"
    for path, method, scopes in (
        ("/api/v1/rvc/models", "get", ["app.read"]),
        ("/api/v1/rvc/convert", "post", ["app.read", "app.run"]),
    ):
        paths[path][method]["x-required-scopes"] = scopes
        paths[path][method]["security"] = [
            {"cookieAuth": []},
            {"bearerToken": []},
            {"nativeOAuth": scopes},
        ]

    extend_speech_catalogue_paths(paths)
    extend_readiness_paths(paths)

    # Every templated route must expose its parameters to generated clients.
    # Most operations use the same UUID-like string identifiers, while chunk
    # indices are the one numeric route component.
    for path, path_item in paths.items():
        parameter_names = re.findall(r"{([^}]+)}", path)
        if not parameter_names:
            continue
        for method, definition in path_item.items():
            if method not in {"get", "put", "post", "delete", "patch"}:
                continue
            parameters = definition.setdefault("parameters", [])
            documented = {
                parameter.get("name") for parameter in parameters if parameter.get("in") == "path"
            }
            for name in parameter_names:
                if name in documented:
                    continue
                schema = (
                    {"type": "integer", "minimum": 0} if name == "index" else {"type": "string"}
                )
                parameters.append(
                    {
                        "name": name,
                        "in": "path",
                        "required": True,
                        "schema": schema,
                    }
                )
    state_parameters(paths)
    state_scopes(paths)
    return document
