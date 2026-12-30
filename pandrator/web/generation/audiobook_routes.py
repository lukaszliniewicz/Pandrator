"""Authenticated HTTP transport for audiobook setup and speech previews."""

from __future__ import annotations

from flask import jsonify, request

from ..http.idempotency import IdempotencyConflict, IdempotencyInProgress
from ..http.request_errors import error_message, not_found_response
from ..plans.speech_plan_preview import preview_speech_segment
from ..providers.installed_speech_model import SpeechVoiceNotChosen
from ..settings.guest_run_choices import require_guest_run_choices
from ..settings.settings_policy import RevisionConflict
from ..voices.voice_setup import configure_voice_setup, get_voice_setup
from .audiobook_generation_preparation import prepare_audiobook_generation
from .audiobook_schemas import (
    AudiobookGenerationPreparationRequest,
    AudiobookSegmentationPreviewRequest,
    AudiobookSetupConfigureRequest,
    SpeechPlanPreviewRequest,
    VoiceSetupConfigureRequest,
)
from .audiobook_setup import (
    configure_audiobook_setup,
    get_audiobook_setup,
    preview_audiobook_segmentation,
)


def register_audiobook_routes(app, context) -> None:
    """Register revisioned audiobook setup and read-only preview endpoints."""

    services, guards = context.services, context.guards
    setup_path = "/api/v1/sessions/<session_id>/audiobook-setup"
    voice_setup_path = "/api/v1/sessions/<session_id>/voice-setup"
    preview_path = "/api/v1/sessions/<session_id>/speech-plan/preview"

    @app.post("/api/v1/sessions/<session_id>/audiobook-generation-preparation")
    @guards.require_scope("app.run")
    def prepare_generation(session_id):
        try:
            payload = AudiobookGenerationPreparationRequest.model_validate(
                request.get_json(silent=True) or {}
            ).model_dump(mode="json")
            # The blocks are cut for the model that will speak them.
            services.generation.keep_installed_model(
                session_id, settings_source_run_id=payload["settings_source_run_id"]
            )
            return jsonify(prepare_audiobook_generation(services, session_id, **payload))
        except SpeechVoiceNotChosen as error:
            return guards.error_response(error.code, str(error), 409, error.details)
        except (KeyError, ValueError, RevisionConflict) as error:
            return failure(error)

    @app.post("/api/v1/sessions/<session_id>/audiobook-segmentation-preview")
    @guards.require_scope("app.read")
    def preview_segmentation(session_id):
        try:
            payload = AudiobookSegmentationPreviewRequest.model_validate(
                request.get_json(silent=True) or {}
            ).model_dump(mode="json")
            if rejected := guards.inline_credential_error(payload):
                return rejected
            require_guest_run_choices(
                services.database, session_id, {"tts": payload.get("tts") or {}}
            )
            return jsonify(preview_audiobook_segmentation(services, session_id, **payload))
        except (KeyError, ValueError, RevisionConflict) as error:
            return failure(error)

    def failure(error):
        if isinstance(error, KeyError):
            return not_found_response(error, "Audiobook project not found.", guards.error_response)
        if isinstance(error, RevisionConflict):
            return guards.error_response("revision_conflict", str(error), 409)
        if isinstance(error, (IdempotencyConflict, IdempotencyInProgress)):
            return guards.error_response(
                error.code,
                str(error),
                409,
                {"retryable": error.retryable},
            )
        return guards.error_response("validation_error", error_message(error), 422)

    def voice_setup_failure(error):
        if isinstance(error, KeyError):
            return not_found_response(
                error, "Voice setup project not found.", guards.error_response
            )
        if isinstance(error, RevisionConflict):
            return guards.error_response("revision_conflict", str(error), 409)
        if isinstance(error, (IdempotencyConflict, IdempotencyInProgress)):
            return guards.error_response(
                error.code,
                str(error),
                409,
                {"retryable": error.retryable},
            )
        return guards.error_response("validation_error", str(error), 422)

    @app.get(setup_path, endpoint="get_audiobook_setup")
    @guards.require_scope("app.read")
    def get_setup(session_id):
        try:
            with services.database.session() as session:
                return jsonify(get_audiobook_setup(services, session, session_id))
        except (KeyError, ValueError) as error:
            return failure(error)

    @app.patch(setup_path, endpoint="configure_audiobook_setup")
    @guards.require_scope("app.write")
    def configure_setup(session_id):
        try:
            payload = AudiobookSetupConfigureRequest.model_validate(
                request.get_json(silent=True) or {}
            ).model_dump(mode="json")
            key = request.headers.get("Idempotency-Key", "")
            try:
                services.idempotency.validate_key(key)
            except ValueError as error:
                return guards.error_response("idempotency_key_required", str(error), 400)

            with services.database.immediate_session() as session:
                # Confirm the session and current audiobook snapshot before
                # reserving a retry identity. This avoids durable reservations
                # for invalid or non-audiobook sessions.
                get_audiobook_setup(services, session, session_id)
                reservation = services.idempotency.begin(
                    session,
                    principal=guards.principal(),
                    operation_id="configureAudiobook",
                    idempotency_key=key,
                    payload={"session_id": session_id, **payload},
                )
                if reservation.response is not None:
                    response_payload, status = reservation.response
                    response = jsonify(response_payload)
                    response.status_code = status
                    response.headers["Idempotency-Replayed"] = "true"
                    return response
                result = configure_audiobook_setup(
                    services,
                    session,
                    session_id,
                    **payload,
                )
                services.idempotency.complete(
                    session,
                    reservation,
                    response=result,
                    status_code=200,
                    resource_kind="audiobook_setup",
                    resource_id=session_id,
                )
            return jsonify(result)
        except (
            KeyError,
            ValueError,
            RevisionConflict,
            IdempotencyConflict,
            IdempotencyInProgress,
        ) as error:
            return failure(error)

    @app.get(voice_setup_path, endpoint="get_voice_setup")
    @guards.require_scope("app.read")
    def get_shared_voice_setup(session_id):
        try:
            with services.database.session() as session:
                return jsonify(get_voice_setup(services, session, session_id))
        except (KeyError, ValueError) as error:
            return voice_setup_failure(error)

    @app.patch(voice_setup_path, endpoint="configure_voice_setup")
    @guards.require_scope("app.write")
    def configure_shared_voice_setup(session_id):
        try:
            payload = VoiceSetupConfigureRequest.model_validate(
                request.get_json(silent=True) or {}
            ).model_dump(mode="json")
            key = request.headers.get("Idempotency-Key", "")
            try:
                services.idempotency.validate_key(key)
            except ValueError as error:
                return guards.error_response("idempotency_key_required", str(error), 400)

            with services.database.immediate_session() as session:
                # Validate the session and workflow before reserving the retry key.
                get_voice_setup(services, session, session_id)
                reservation = services.idempotency.begin(
                    session,
                    principal=guards.principal(),
                    operation_id="configureVoiceSetup",
                    idempotency_key=key,
                    payload={"session_id": session_id, **payload},
                )
                if reservation.response is not None:
                    response_payload, status = reservation.response
                    response = jsonify(response_payload)
                    response.status_code = status
                    response.headers["Idempotency-Replayed"] = "true"
                    return response
                result = configure_voice_setup(
                    services,
                    session,
                    session_id,
                    **payload,
                )
                services.idempotency.complete(
                    session,
                    reservation,
                    response=result,
                    status_code=200,
                    resource_kind="voice_setup",
                    resource_id=session_id,
                )
            return jsonify(result)
        except (
            KeyError,
            ValueError,
            RevisionConflict,
            IdempotencyConflict,
            IdempotencyInProgress,
        ) as error:
            return voice_setup_failure(error)

    @app.post(preview_path, endpoint="preview_speech_segment")
    @guards.require_scope("app.read")
    def preview_segment(session_id):
        try:
            payload = SpeechPlanPreviewRequest.model_validate(
                request.get_json(silent=True) or {}
            ).model_dump(mode="json")
            return jsonify(
                preview_speech_segment(
                    services,
                    session_id,
                    **payload,
                )
            )
        except (KeyError, ValueError, RevisionConflict) as error:
            return failure(error)


__all__ = ["register_audiobook_routes"]
