"""Speak a short text, so that a person can hear a voice before it is used."""

from __future__ import annotations

import hashlib
import json
import logging
import os
from typing import TYPE_CHECKING, Any

from pandrator.logic.tts_retry import DEFAULT_TTS_MAX_ATTEMPTS, retry_reason_suffix
from pandrator.runtime import DataPaths

from ..access.speech_preview_policy import preview_execution_workspace
from ..artifacts.artifacts import ArtifactService
from ..credentials.credentials import hydrate_tts_settings
from ..db.database import Database
from ..db.models import new_id
from ..jobs.jobs import JobQueue
from ..jobs.usage_records import tts_usage_event
from ..providers.speech_service_urls import speech_service_urls
from ..voices.voice_references import VoiceReferences

if TYPE_CHECKING:
    from ..credentials.manager_proxy import LocalManagerProxy
    from ..providers.tts_providers import TtsProviderRegistry

logger = logging.getLogger(__name__)


class VoicePreviews:
    """The job behind "Listen" beside a voice."""

    def __init__(
        self,
        database: Database,
        paths: DataPaths,
        artifacts: ArtifactService,
        jobs: JobQueue,
        tts_providers: TtsProviderRegistry,
        voice_references: VoiceReferences,
        manager_bridge: LocalManagerProxy | None,
    ):
        self.database = database
        self.paths = paths
        self.artifacts = artifacts
        self.jobs = jobs
        self.tts_providers = tts_providers
        self.voice_references = voice_references
        self.manager_bridge = manager_bridge

    def run(self, payload, progress, cancel_event):
        """Generate a workspace audition under current execution and IO fences."""
        from sqlalchemy.orm import Session

        from pandrator.logic import tts_handler
        from pandrator.logic.tts_io_policy import TtsIoDenied, tts_io_scope
        from pandrator.logic.tts_service_identity import (
            SERVICE_ADDRESS_SETTINGS,
            normalize_service_id,
        )

        from ..cast.speech_input_contracts import SpeechInputOwner, validate_speech_input_pin
        from ..cast.speech_inputs import check_speech_input, load_speech_input
        from ..ownership.credential_identity import credential_namespace
        from ..ownership.usage_identity import bind_usage_ownership
        from ..providers.speech_preview_settings import public_preview_settings
        from ..providers.voice_provider_settings import check_voice_provider_settings

        captured_workspace: str | None = None
        host_allowed: bool | None = None
        speech_input = validate_speech_input_pin(payload.get("speech_input"))
        retained_audio_hash: str | None = None

        def prove(session: Session | None = None) -> str:
            if session is None:
                with self.database.snapshot_session() as current:
                    return prove(current)
            owner = preview_execution_workspace(
                session, payload, expected_workspace_id=captured_workspace
            )
            check_voice_provider_settings(session, payload, owner)
            if (
                host_allowed is not None
                and credential_namespace(session, owner).host_credentials_allowed != host_allowed
            ):
                raise ValueError("The host credential policy changed during execution.")
            if speech_input is not None:
                check_speech_input(
                    session,
                    speech_input,
                    owner=SpeechInputOwner(owner),
                    audio_sha256=retained_audio_hash,
                )
            return owner

        with self.database.snapshot_session() as session:
            workspace_id = prove(session)
            captured_workspace = workspace_id
            host_allowed = credential_namespace(session, workspace_id).host_credentials_allowed
        text = str(payload.get("text") or "").strip()
        if not text:
            raise ValueError("Preview text is required.")
        submitted = dict(payload.get("settings") or {})

        def hydrate() -> tuple[dict[str, Any], str, str]:
            prove()
            current = hydrate_tts_settings(
                self.database,
                self.paths,
                submitted,
                manager_bridge=self.manager_bridge,
                workspace_id=workspace_id,
            )
            prove()
            selected = str(current.get("service") or current.get("tts_service") or "XTTS")
            if selected.strip().lower() in {"openai compatible", "openai-compatible", "custom"}:
                selected = str(current.get("openai_audio_endpoint") or selected)
            profile = tts_handler.get_service_config(current, selected) or {}
            connection_id = normalize_service_id(profile.get("id") or profile.get("name"))
            if not connection_id or (
                current.get("preview_service_id")
                and normalize_service_id(current["preview_service_id"]) != connection_id
            ):
                raise ValueError("The preview service no longer matches its saved connection.")
            key_env = str(profile.get("api_key_env") or "")
            key = str(profile.get("api_key") or "")
            if host_allowed and key_env:
                key = os.getenv(key_env, "").strip() or key
            identity = {
                name: profile.get(name)
                for name in (
                    "id",
                    "adapter",
                    "api_base",
                    "base_url",
                    "connection_mode",
                    "vertex_project",
                    "vertex_location",
                    "location",
                )
            }
            identity["credential"] = key
            pin = hashlib.sha256(
                json.dumps(identity, sort_keys=True, default=str).encode()
            ).hexdigest()
            return current, pin, key

        settings, credential_pin, credential_value = hydrate()

        def before_io() -> None:
            if cancel_event.is_set():
                raise ValueError("Voice preview was cancelled before its next request.")
            _current, current_pin, _credential = hydrate()
            if current_pin != credential_pin:
                raise ValueError("The preview connection or credential changed during execution.")

        if cancel_event.is_set():
            return {}
        progress(0.1, "Requesting voice preview")
        urls = speech_service_urls(settings)
        service_id = normalize_service_id(
            settings.get("preview_service_id")
            or self.tts_providers.service_id_for_settings(settings)
        )
        adapter_id = self.tts_providers.service_id_for_settings(settings)
        api_base = str(settings.get("preview_api_base") or "").strip()
        url_key = SERVICE_ADDRESS_SETTINGS.get(adapter_id)
        if url_key and api_base:
            urls[url_key] = api_base
        with self.jobs.secret_redactor.scoped_values((credential_value,)):
            try:
                with tts_io_scope(
                    before_io,
                    allow_environment_credentials=host_allowed,
                    allow_host_adc=host_allowed,
                    redact_diagnostic=self.jobs.secret_redactor.redact,
                ):
                    before_io()
                    if "speech_input" not in payload:
                        settings = self.voice_references.prepare_audio_cpp(
                            settings, workspace_id=workspace_id
                        )
                    elif speech_input is not None:
                        settings = load_speech_input(
                            self.database,
                            self.paths,
                            speech_input,
                            settings,
                            owner=SpeechInputOwner(workspace_id),
                            before_io=before_io,
                        )
                        retained_audio_hash = str(settings.get("audio_cpp_voice_ref_hash") or "")
                        if not retained_audio_hash:
                            raise ValueError("The retained speech reference is unavailable.")
                    before_io()
                    self.voice_references.require_qwen_voice(
                        settings,
                        base_url=urls["kobold_qwen_base_url"],
                        verified=set(),
                        workspace_id=workspace_id,
                    )
                    before_io()
                    audio = self.tts_providers.synthesize(
                        text,
                        settings,
                        max_attempts=int(settings.get("max_attempts") or DEFAULT_TTS_MAX_ATTEMPTS),
                        cancel_event=cancel_event,
                        retry_callback=lambda attempt, total, delay, reason="": progress(
                            0.1,
                            f"Voice preview retry {attempt} of {total} in {delay:.1f}s"
                            + retry_reason_suffix(reason),
                        ),
                        recovery_callback=lambda cycle, total, timeout: progress(
                            0.1,
                            f"Waiting for Qwen3 TTS to recover ({cycle}/{total}, up to {timeout:.0f}s)",
                        ),
                        **urls,
                    )
            except TtsIoDenied:
                raise
            except Exception as error:
                import traceback

                message = self.jobs.secret_redactor.redact(error)
                trace = self.jobs.secret_redactor.redact(traceback.format_exc())
                logger.error("Voice preview failed: %s\n%s", message, trace)
                raise RuntimeError(message) from None
        if cancel_event.is_set():
            return {}
        if audio is None:
            raise RuntimeError("The speech service did not return preview audio.")
        prove()
        generation_prompt = str(settings.get("generation_prompt") or "").strip()
        seed = settings.get("seed")
        if seed is None:
            seed = settings.get("audio_cpp_seed")
        preview_identity = {
            "service_id": service_id,
            "service_adapter": str(settings.get("preview_adapter") or ""),
            "model": str(settings.get("model") or ""),
            "voice": str(settings.get("voice") or ""),
            "language": str(settings.get("language") or ""),
            "preview_text": text,
            "generation_prompt": generation_prompt,
            "seed": seed if seed is not None else None,
        }
        preview_job_id = str(payload.get("_job_id") or "").strip() or new_id()
        preview_key = hashlib.sha256(
            json.dumps(
                {**preview_identity, "preview_job_id": preview_job_id, "attempt_id": new_id()},
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        prove()
        target_dir = self.paths.artifacts / "tts-previews" / workspace_id
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / f"{preview_key}.wav"
        identity = None
        committed = False
        try:
            prove()
            with target.open("xb") as output:
                stat = os.fstat(output.fileno())
                identity = stat.st_dev, stat.st_ino
                audio.export(output, format="wav")
            preview_settings = public_preview_settings(settings)
            prepared = self.artifacts.prepare_registration(target, settings=preview_settings)
            with self.database.immediate_session() as session:
                prove(session)
                artifact = self.artifacts.register_in_session(
                    session,
                    target,
                    kind="audio",
                    role="tts_voice_preview",
                    workspace_id=workspace_id,
                    settings=preview_settings,
                    parent_ids=[speech_input["artifact_id"]] if speech_input is not None else None,
                    metadata={
                        **preview_identity,
                        "preview_job_id": preview_job_id,
                        "service": settings.get("service"),
                        "generation_settings": preview_settings,
                    },
                    _prepared=prepared,
                )
                session.flush()
                usage = tts_usage_event(
                    "",
                    settings,
                    text,
                    len(audio),
                    job_id=str(payload.get("_job_id") or "") or None,
                    artifact_id=artifact.id,
                )
                if usage is not None:
                    bind_usage_ownership(session, usage)
                    session.add(usage)
            committed = True
        finally:
            if not committed and identity is not None:
                try:
                    stat = target.lstat()
                    if (stat.st_dev, stat.st_ino) == identity:
                        target.unlink()
                except OSError:
                    pass
        progress(1.0, "Preview ready")
        return {"artifact_id": artifact.id, "duration_ms": len(audio), "workspace_id": workspace_id}
