"""HTTP route definitions for the browser and API clients."""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path
from typing import Any

from flask import (
    Flask,
    Response,
    jsonify,
    request,
    send_file,
    send_from_directory,
)

from pandrator.version import PANDRATOR_VERSION

from .accounts.account_routes import register_account_routes
from .accounts.automation_routes import register_automation_routes
from .accounts.workspace_recovery_routes import register_workspace_recovery_routes
from .accounts.workspace_routes import register_workspace_routes
from .artifacts.artifact_routes import register_artifact_routes
from .artifacts.artifact_selection import (
    choose_artifact,
    clear_selection,
    rerun_impact,
    stage_history,
    trash_stage_artifact,
)
from .artifacts.project_space_routes import register_project_space_routes
from .cast.generation_control_routes import register_generation_control_routes
from .credentials.credentials import (
    redact_inline_secrets,
)
from .credentials.managed_services import binding_for_provider, normalize_tts_provider_id
from .credentials.manager_credential import is_loopback_address as _is_loopback_address
from .credentials.manager_proxy import register_manager_routes
from .dispatch.assistant_work_routes import register_assistant_work_routes
from .dispatch.dispatch_routes import register_dispatch_routes
from .dispatch.media_edit_dispatch_routes import register_media_edit_dispatch_routes
from .dispatch.source_cleaning_dispatch_routes import (
    register_source_cleaning_dispatch_routes,
)
from .dispatch.speech_optimization_dispatch_routes import (
    register_speech_optimization_dispatch_routes,
)
from .exports.comparison_export_routes import register_comparison_export_routes
from .generation.audiobook_routes import register_audiobook_routes
from .generation.generation_recast_routes import register_generation_recast_routes
from .generation.generation_routes import register_generation_routes
from .generation.job_routes import register_job_routes
from .http.auth_routes import register_auth_routes
from .http.domain_blueprints import DomainBlueprints
from .http.http_idempotency import MutationIdempotency, register_request_lookup_routes
from .http.http_serialization import job_payload as _job_payload
from .http.route_context import RouteContext
from .http.schemas import (
    StageSelectionUpdate,
)
from .http_compression import compress_file
from .languages.project_export_bundle_routes import register_project_export_bundle_routes
from .languages.project_operation_routes import register_project_operation_routes
from .languages.translation_project_routes import register_translation_project_routes
from .library.library_routes import register_library_routes
from .media_edit.media_edit_routes import register_media_edit_routes
from .openapi import build_openapi_document
from .ownership.settings_identity import settings_workspace_id, workspace_setting_in_workspace
from .plans.performance_routes import register_performance_routes
from .plans.speech_selection_routes import register_speech_selection_routes
from .project_copy.project_copy_routes import register_project_copy_routes
from .projects.project_folder_routes import register_project_folder_routes
from .projects.project_sharing_routes import register_project_sharing_routes
from .providers.provider_routes import register_provider_routes
from .providers.readiness_routes import register_readiness_routes
from .providers.service_routes import register_service_routes
from .public_links.public_link_routes import register_public_link_routes
from .public_links.reviews import PublicTranslationReviewService
from .public_links.service import PublicLinkService
from .sessions.bundle_routes import register_bundle_routes
from .sessions.event_routes import register_event_routes
from .sessions.session_purge_job_routes import register_session_purge_job_routes
from .sessions.session_purge_routes import register_session_purge_routes
from .sessions.session_routes import (
    register_session_lifecycle_routes,
    register_session_list_routes,
)
from .sessions.session_settings_routes import register_session_settings_routes
from .settings.assistant_routes import register_assistant_routes
from .settings.library_file_routes import register_library_file_routes
from .settings.parameter_definitions import describe_parameters
from .settings.settings_routes import register_settings_routes
from .sounds.sound_job_routes import register_sound_job_routes
from .sounds.sound_project_routes import register_project_sound_routes
from .sounds.sound_routes import register_sound_routes
from .sources.pdf_routes import register_pdf_routes
from .sources.source_left_out_routes import register_source_left_out_routes
from .sources.source_routes import (
    register_source_document_routes,
    register_source_ingestion_routes,
    register_source_library_routes,
)
from .sources.upload_routes import register_upload_routes
from .subtitles.source_passage_routes import register_source_passage_routes
from .subtitles.subtitle_review_routes import register_subtitle_review_routes
from .subtitles.subtitle_source_routes import register_subtitle_source_routes
from .transcription.quick_transcription_routes import register_quick_transcription_routes
from .transcription.transcription_readiness_routes import register_transcription_readiness_routes
from .voices.audio_import_routes import register_audio_import_routes
from .voices.google_voice_design_routes import register_google_voice_design_routes
from .voices.pronunciation_routes import register_pronunciation_routes
from .voices.rvc_routes import register_rvc_routes
from .voices.voice_catalog_routes import register_voice_catalog_routes
from .voices.voice_routes import register_voice_routes
from .workflow.agent_run_routes import register_agent_run_routes
from .workflow.outcome_plan_routes import register_outcome_plan_routes
from .workflow.rerun_audio_impact import stage_audio_impact
from .workflow.running_work_routes import register_running_work_routes
from .workflow.session_flow_routes import register_session_flow_routes
from .workflow.workflow_improvements_routes import register_workflow_improvements_routes
from .workflow.workflow_plan_routes import register_workflow_plan_routes
from .workflow.workflow_routes import (
    WorkflowRouteContext,
    register_workflow_job_routes,
    register_workflow_session_routes,
)


@cache
def _openapi_body() -> bytes:
    """Written once: it costs half a second, stays the same and needs no sign-in."""
    return json.dumps(build_openapi_document(), sort_keys=True).encode()


SSE_EVENT_FIELDS = {
    "job_kind",
    "session_id",
    "workflow_run_id",
    "generation_run_id",
    "output_assembly_id",
    "source_id",
    "source_asset_id",
    "source_artifact_id",
    "artifact_id",
    "agent_run_id",
    "training_id",
    "training_run_id",
    "voice_id",
    "sample_id",
    "upload_id",
    "document_id",
    "model_id",
    "status",
    "progress",
    "detail",
    "code",
    "reason",
    "retry_after_ms",
    "changed_entities",
}


def _sse_event_payload(event) -> dict[str, Any]:
    """Project a durable event onto the small, secret-free browser contract."""
    source = event.data if isinstance(event.data, dict) else {}
    payload = {key: source[key] for key in SSE_EVENT_FIELDS if key in source}
    payload["job_id"] = event.work_id
    payload["created_at"] = event.created_at.isoformat()
    return redact_inline_secrets(payload)


def register_routes(flask_app: Flask, context: RouteContext) -> None:
    """Register route handlers on Blueprints grouped by backend domain."""

    services = context.services
    app = DomainBlueprints(flask_app)
    paths = services.paths
    migration = services.migration
    database = services.database
    capability_service = services.capabilities
    sessions = services.sessions
    workflows = services.workflows
    workflow_handlers = services.workflow_handlers
    static_dir = context.static_dir
    error_response = context.guards.error_response
    inline_credential_error = context.guards.inline_credential_error
    require_scope = context.guards.require_scope

    idempotency = MutationIdempotency(context)

    def enrich_manager_plan(
        manager_plan: dict[str, Any],
        requested_plan: dict[str, Any],
    ) -> dict[str, Any]:
        desired = requested_plan.get("desired")
        if not isinstance(desired, dict):
            return manager_plan
        removals = {
            str(component_id)
            for component_id, state in desired.items()
            if isinstance(state, dict) and state.get("present") is False
        }
        if not removals:
            return manager_plan
        with database.session() as db_session:
            workspace_id = settings_workspace_id(db_session)
            setting = workspace_setting_in_workspace(db_session, workspace_id, "services.tts")
            value = (
                dict(setting.value_json)
                if setting is not None and isinstance(setting.value_json, dict)
                else {}
            )
        selected_provider = normalize_tts_provider_id(
            value.get("service") or value.get("tts_service")
        )
        impacts: list[dict[str, Any]] = []
        for record in value.get("provider_configs") or []:
            if not isinstance(record, dict):
                continue
            provider_id = normalize_tts_provider_id(
                record.get("id") or record.get("name") or record.get("provider")
            )
            binding = binding_for_provider(provider_id)
            if (
                binding is None
                or binding.component_id not in removals
                or str(record.get("connection_mode") or "external") != "managed_local"
            ):
                continue
            impacts.append(
                {
                    "kind": "managed_tts_binding",
                    "component_id": binding.component_id,
                    "provider_id": binding.provider_id,
                    "service_id": binding.service_id,
                    "label": str(record.get("name") or binding.provider_id),
                    "selected_default": provider_id == selected_provider,
                    "message": (
                        f"{record.get('name') or binding.provider_id} is "
                        "configured to use this managed local component. "
                        "Switch it to an external endpoint or reinstall the "
                        "component before generating speech."
                    ),
                }
            )
        if not impacts:
            return manager_plan
        enriched = dict(manager_plan)
        enriched["application_impacts"] = {
            "managed_provider_bindings": impacts,
        }
        return enriched

    register_manager_routes(
        app,
        require_scope=require_scope,
        error_response=error_response,
        proxy=services.manager_bridge,
        plan_response_transform=enrich_manager_plan,
    )
    register_workspace_routes(app, context)
    register_workspace_recovery_routes(app, context)
    register_automation_routes(app, context)
    register_assistant_routes(app, context)
    register_workflow_plan_routes(app, context)
    register_media_edit_routes(app, context)
    register_media_edit_dispatch_routes(app, context)
    register_dispatch_routes(app, context)
    register_workflow_improvements_routes(app, context)
    register_source_cleaning_dispatch_routes(app, context)
    register_speech_optimization_dispatch_routes(app, context)
    register_assistant_work_routes(app, context)

    register_performance_routes(app, context)

    register_generation_control_routes(app, context)
    register_request_lookup_routes(app, context)

    register_generation_recast_routes(app, context)

    register_audiobook_routes(app, context)

    register_session_purge_routes(app, context)
    register_library_file_routes(app, context)
    register_library_routes(app, context)
    register_running_work_routes(app, context)

    register_session_purge_job_routes(app, context)
    register_comparison_export_routes(app, context)
    register_speech_selection_routes(app, context)

    register_voice_catalog_routes(app, context)

    register_sound_routes(app, context)
    register_project_sound_routes(app, context)
    register_sound_job_routes(app, context)
    register_audio_import_routes(app, context)
    register_voice_routes(app, context)
    register_google_voice_design_routes(app, context)
    register_quick_transcription_routes(app, context)
    register_transcription_readiness_routes(app, context)
    register_readiness_routes(app, context)

    @app.get("/api/v1/health")
    def health():
        return jsonify(
            {
                "status": "ok",
                "service": "pandrator",
                "version": PANDRATOR_VERSION,
                "protocol_version": "v1",
                "database": paths.database.name,
                "migration": migration.get("status"),
                "ready": True,
            }
        )

    @app.get("/api/v1/system/identity")
    @require_scope("app.read")
    def system_identity():
        identity = services.identity.snapshot(observed_origin=request.url_root)
        return jsonify(identity.model_dump(mode="json"))

    @app.get("/api/v1/parameter-definitions")
    @require_scope("app.read")
    def parameter_definitions():
        raw_limit = request.args.get("limit")
        if raw_limit is None:
            limit = 100
        else:
            try:
                limit = int(raw_limit)
            except (TypeError, ValueError):
                return error_response(
                    "validation_error",
                    "limit must be an integer from 1 through 300",
                    422,
                )
        try:
            payload = describe_parameters(
                sections=request.args.getlist("section"),
                names=request.args.getlist("name"),
                workflow_kind=request.args.get("workflow_kind"),
                query=request.args.get("query"),
                limit=limit,
            )
        except ValueError as error:
            return error_response("validation_error", str(error), 422)
        return jsonify(payload)

    @app.get("/api/v1/openapi.json")
    def openapi():
        return Response(_openapi_body(), mimetype="application/json")

    register_auth_routes(app, context)

    @app.get("/api/v1/capabilities")
    @require_scope("app.read")
    def capabilities():
        force = request.args.get("refresh", "").lower() in {"1", "true", "yes"}
        payload = capability_service.get(
            local_mode=_is_loopback_address(request.remote_addr),
            force=force,
            host_visible=context.guards.caller_sees_the_host(),
        )
        payload["application"] = {"version": PANDRATOR_VERSION}
        return jsonify(payload)

    @app.get("/pandrator-logo.webp")
    def pandrator_logo_webp():
        """Serve the web-sized application mark used by the SPA shell."""
        return send_from_directory(
            static_dir,
            "pandrator-logo.webp",
            mimetype="image/webp",
        )

    @app.get("/favicon-32.png")
    def pandrator_favicon():
        """Serve the browser icon without requiring authentication."""
        return send_from_directory(static_dir, "favicon-32.png")

    register_service_routes(app, context, idempotency=idempotency)

    register_session_list_routes(
        app,
        context,
    )

    register_settings_routes(app, context)

    register_session_lifecycle_routes(
        app,
        context,
        idempotency=idempotency,
    )

    register_session_settings_routes(app, context, idempotency=idempotency)

    register_outcome_plan_routes(app, context)

    register_source_library_routes(app, context, idempotency=idempotency)

    register_subtitle_source_routes(app, services, require_scope, error_response)

    register_source_passage_routes(app, context)

    register_source_left_out_routes(app, context)

    register_session_flow_routes(app, context)

    register_project_folder_routes(app, context)

    register_project_sharing_routes(app, context)

    public_links = PublicLinkService(services.database, services.auth, services.audit)
    public_reviews = PublicTranslationReviewService(
        services.database,
        services.subtitle_review,
        services.audit,
        services.idempotency,
    )
    context.guards.app.extensions["pandrator_public_links"] = public_links
    context.guards.app.extensions["pandrator_public_reviews"] = public_reviews
    register_public_link_routes(app, context, public_links, public_reviews)

    register_project_copy_routes(app, context)

    register_translation_project_routes(
        app,
        services,
        require_scope,
        error_response,
        context.guards.principal,
        access_context=context.guards.access_context,
    )

    register_project_operation_routes(app, context)

    register_project_export_bundle_routes(app, context)

    register_source_document_routes(app, context)

    register_generation_routes(app, context, idempotency=idempotency)

    register_agent_run_routes(app, context)

    register_bundle_routes(app, context)

    register_job_routes(app, context)

    workflow_route_context = WorkflowRouteContext(
        database=database,
        sessions=sessions,
        workflows=workflows,
        workflow_handlers=workflow_handlers,
        require_scope=require_scope,
        error_response=error_response,
        inline_credential_error=inline_credential_error,
        connection_scope_error=context.guards.connection_scope_error,
        jsonify=lambda value: jsonify(value),
        request=lambda: request,
        stage_history=lambda session, session_id, stage_key, **kwargs: stage_history(
            session, session_id, stage_key, **kwargs
        ),
        trash_stage_artifact=lambda session, session_id, stage_key, artifact_id: (
            trash_stage_artifact(session, session_id, stage_key, artifact_id)
        ),
        rerun_impact=lambda session, session_id, stage_key: rerun_impact(
            session, session_id, stage_key
        ),
        audio_impact=lambda session_id, stage_key: stage_audio_impact(
            workflows, workflow_handlers, session_id, stage_key
        ),
        choose_artifact=lambda session, session_id, stage_key, artifact_id: choose_artifact(
            session, session_id, stage_key, artifact_id
        ),
        clear_selection=lambda session, session_id, stage_key: clear_selection(
            session, session_id, stage_key
        ),
        selection_update_type=lambda: StageSelectionUpdate,
        job_payload=lambda job: _job_payload(job),
        access_context=context.guards.access_context,
    )
    register_workflow_session_routes(app, workflow_route_context)

    register_subtitle_review_routes(app, context)

    register_workflow_job_routes(app, workflow_route_context)

    register_event_routes(app, context)

    register_upload_routes(app, context)

    register_source_ingestion_routes(app, context)

    register_artifact_routes(app, context)
    register_project_space_routes(app, context)

    register_pdf_routes(app, context)

    register_provider_routes(app, context)

    register_pronunciation_routes(app, context)

    @app.get("/api/v1/audit/events")
    @require_scope("app.admin")
    def audit_events():
        principal_subject = str(request.args.get("principal_subject") or "").strip() or None
        return jsonify(
            {
                "items": services.audit.list(
                    principal_subject=principal_subject,
                    limit=request.args.get("limit", 100, type=int) or 100,
                )
            }
        )

    register_rvc_routes(app, context)

    @app.get("/_app/<path:asset_path>")
    def frontend_asset(asset_path: str):
        suffix = Path(asset_path).suffix.lower()
        mimetype = "text/javascript" if suffix in {".js", ".mjs"} else None
        response = send_from_directory(
            static_dir / "_app",
            asset_path,
            mimetype=mimetype,
        )
        # Only these names change with their content; version.json, which tells
        # an open page that there is an update, keeps its name.
        response.headers["Cache-Control"] = (
            "public, max-age=31536000, immutable"
            if asset_path.startswith("immutable/")
            else "no-cache"
        )
        return compress_file(response, static_dir / "_app" / asset_path)

    @app.get("/")
    @app.get("/<path:client_path>")
    def spa(client_path: str = ""):
        if client_path.startswith("api/"):
            # Not ``not_found``: nothing is missing, this version does not know the request.
            return error_response("route_not_found", "API route not found.", 404)
        index = static_dir / "index.html"
        if not index.is_file():
            return Response(
                "Pandrator web assets have not been built. Run the frontend build first.",
                status=503,
                mimetype="text/plain",
            )
        response = send_file(index)
        response.headers["Cache-Control"] = "no-store"
        return response

    register_account_routes(app, context)
    app.register(flask_app)
