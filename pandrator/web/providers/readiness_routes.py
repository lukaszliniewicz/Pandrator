"""GET /api/v1/readiness: who can read, transcribe and answer as a language model."""

from __future__ import annotations

from flask import jsonify, request
from sqlalchemy import exists, select

from ..access.contracts import WorkspaceNotFound
from ..credentials.credentials import (
    is_own_endpoint,
    provider_credential_status,
    provider_environment_variable,
)
from ..credentials.managed_services import configured_tts_provider_ids
from ..db.models import GenerationRun, Project, Provider, SessionRecord
from ..http.domain_blueprints import DomainBlueprints
from ..http.route_context import RouteContext
from ..ownership.credential_identity import credential_namespace
from .readiness import language_model_readiness, speech_readiness, transcription_readiness
from .speech_catalogue_access import SpeechScopeInvalid, require_speech_access
from .stt_providers import stt_catalogue_snapshot


def register_readiness_routes(app: DomainBlueprints, context: RouteContext) -> None:
    database = context.services.database
    paths = context.services.paths
    tts_catalogue = context.services.tts_catalogue
    error_response = context.guards.error_response

    @app.get("/api/v1/readiness")
    @context.guards.require_scope("app.read")
    def readiness():
        try:
            with database.snapshot_session() as db_session:
                access = require_speech_access(
                    db_session,
                    context.guards.access_context(),
                    request.args.get("workspace_id"),
                )
                workspace_id = access.workspace.id
                settings = tts_catalogue._settings(db_session=db_session, workspace_id=workspace_id)
                allow_host_adc = credential_namespace(
                    db_session, workspace_id=workspace_id
                ).host_credentials_allowed
                has_spoken = bool(
                    db_session.scalar(
                        select(
                            exists()
                            .where(GenerationRun.session_id == SessionRecord.id)
                            .where(SessionRecord.project_id == Project.id)
                            .where(Project.workspace_id == workspace_id)
                            .where(GenerationRun.status == "completed")
                        )
                    )
                )
                providers = [
                    (
                        row.id,
                        row.label,
                        row.provider_key,
                        row.secret_ref,
                        row.options_json,
                        row.base_url,
                    )
                    for row in db_session.scalars(
                        select(Provider).where(
                            Provider.workspace_id == workspace_id, Provider.enabled.is_(True)
                        )
                    )
                ]
        except WorkspaceNotFound:
            return error_response("not_found", "Workspace not found.", 404)
        except SpeechScopeInvalid as error:
            return error_response("validation_error", str(error), 422)

        connections, _revision, defaults, _default_revision = settings
        catalogue, _revision = tts_catalogue.snapshot(
            view="compact",
            workspace_id=workspace_id,
            settings_snapshot=settings,
            allow_host_adc=allow_host_adc,
        )
        stt, _revision = stt_catalogue_snapshot(database, paths, workspace_id=workspace_id)
        language_models = []
        for provider_id, label, key, secret_ref, options, base_url in providers:
            own_server = is_own_endpoint(key, options, base_url)
            language_models.append(
                {
                    "id": provider_id,
                    "label": label,
                    "provider_key": key,
                    "own_server": own_server,
                    **provider_credential_status(
                        database,
                        paths,
                        key,
                        secret_ref,
                        fallback_environment_variable=provider_environment_variable(
                            key, options, base_url
                        ),
                        shared=not own_server,
                        workspace_id=workspace_id,
                    ),
                }
            )
        return jsonify(
            {
                "speech": speech_readiness(
                    catalogue["services"],
                    catalogue["manager"],
                    configured_tts_provider_ids(defaults, connections),
                    has_spoken=has_spoken,
                ),
                "transcription": transcription_readiness(
                    context.services.capabilities.get(local_mode=False), stt["services"]
                ),
                "language_model": language_model_readiness(language_models),
                "manager": {"configured": bool(catalogue["manager"].get("configured"))},
                **access.metadata(),
            }
        )


__all__ = ["register_readiness_routes"]
