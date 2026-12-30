"""The recordings of cloned voices, as speech services want them."""

from __future__ import annotations

import base64
import json
import threading
from collections import OrderedDict
from copy import deepcopy
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from pandrator.runtime import DataPaths

from ..db.database import Database
from ..db.models import Voice
from ..settings.project_choices import VOICES_STAY, acts_for_guest

if TYPE_CHECKING:
    from ..providers.tts_providers import TtsProviderRegistry


class VoiceReferences:
    """Send the recording with a request, or make sure that the server has the voice."""

    def __init__(self, database: Database, paths: DataPaths, tts_providers: TtsProviderRegistry):
        self.database = database
        self.paths = paths
        self.tts_providers = tts_providers
        self._encoded: OrderedDict[str, str] = OrderedDict()
        self._lock = threading.Lock()

    def prepare_audio_cpp(
        self,
        settings: dict[str, Any],
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Link the selected local voice to the newest ready WAV reference."""
        from ..ownership.voice_identity import voice_creation_workspace

        with self.database.session() as session:
            workspace_id = voice_creation_workspace(session, workspace_id=workspace_id).id
        prepared = deepcopy(settings or {})
        if self.tts_providers.service_id_for_settings(prepared) != "audio_cpp":
            return prepared
        if "audio_cpp_voice_ref" in prepared:
            return prepared

        from .voice_library import resolve_audio_cpp_voice_reference

        with self.database.session() as session:
            match = resolve_audio_cpp_voice_reference(
                session, self.paths, prepared, workspace_id=workspace_id
            )

        if match is None:
            return prepared
        content_hash, path, _artifact, sample = match
        with self._lock:
            encoded = self._encoded.get(content_hash)
            if encoded is None:
                encoded = "data:audio/wav;base64," + base64.b64encode(path.read_bytes()).decode(
                    "ascii"
                )
                self._encoded[content_hash] = encoded
                self._encoded.move_to_end(content_hash)
                while len(self._encoded) > 8:
                    self._encoded.popitem(last=False)
            else:
                self._encoded.move_to_end(content_hash)
        prepared["audio_cpp_voice_ref"] = {
            "type": "base64",
            "data": encoded,
        }
        prepared["audio_cpp_voice_ref_hash"] = content_hash
        prepared["audio_cpp_reference_text"] = (
            str(sample.transcript or "").strip() if sample.transcript_reviewed else ""
        )
        return deepcopy(prepared)

    def require_qwen_voice(
        self,
        settings: dict[str, Any],
        *,
        base_url: str,
        verified: set[str],
        workspace_id: str | None = None,
    ) -> None:
        """Refuse a cloned Qwen voice that the speech server does not have.

        A job may only use a voice. Sending its sample to the server again is a job of its
        own, which a person starts in the Voice Library.
        """
        from pandrator.logic import tts_handler

        from ..ownership.voice_identity import voice_creation_workspace
        from ..ownership.voice_queries import voices_in_workspace

        with self.database.session() as session:
            workspace_id = voice_creation_workspace(session, workspace_id=workspace_id).id
        if self.tts_providers.service_id_for_settings(settings) != "kobold_qwen":
            return
        model = tts_handler.resolve_kobold_qwen_model(settings)
        if str(model).strip().lower() not in {
            "voice cloning",
            "qwen3-tts",
            "qwen3-tts-base",
        }:
            return
        requested_voice = str(
            settings.get("speaker") or settings.get("voice") or tts_handler.KOBOLD_QWEN_SAMPLE_VOICE
        ).strip()
        voice_key = requested_voice.removesuffix(".wav").lower()
        if not voice_key or voice_key == tts_handler.KOBOLD_QWEN_SAMPLE_VOICE.lower():
            return
        # A remote catalogue entry or a verified-cache hit cannot authorize a
        # managed reference registered only in another workspace.
        managed = False
        foreign_match = False

        def matching_provider(name, metadata):
            for provider_id, record in dict((metadata or {}).get("providers") or {}).items():
                normalized_provider = (
                    str(provider_id).strip().lower().replace("-", "_").replace(" ", "_")
                )
                if normalized_provider not in {
                    "kobold_qwen",
                    "qwen",
                    "qwen3",
                    "qwen3_tts",
                } or not isinstance(record, dict):
                    continue
                provider_voice = str(record.get("voice_id") or name).removesuffix(".wav").lower()
                if provider_voice == voice_key:
                    return True
            return False

        with self.database.session() as session:
            managed = any(
                matching_provider(voice.name, voice.metadata_json)
                for voice in voices_in_workspace(session, workspace_id=workspace_id)
            )
            if not managed:
                foreign_match = any(
                    matching_provider(name, metadata)
                    for name, metadata in session.execute(
                        select(Voice.name, Voice.metadata_json).where(
                            Voice.workspace_id != workspace_id
                        )
                    )
                )
        # Whether a library has the name is its owner's affair: a guest gets one answer.
        guest_refusal = (
            f"{VOICES_STAY} The speech server does not have this one. Ask the owner of the"
            " project to prepare it again."
            if acts_for_guest()
            else ""
        )
        if foreign_match:
            raise ValueError(
                guest_refusal or "The Qwen voice reference is unavailable in this workspace."
            )
        verified_key = json.dumps([workspace_id, voice_key], separators=(",", ":"))
        if verified_key in verified:
            return

        from pandrator.logic.tts_io_policy import current_tts_io_policy

        if current_tts_io_policy() is not None:
            catalogue = tts_handler.get_kobold_qwen_voice_catalog(
                base_url, api_key=tts_handler._resolve_kobold_qwen_api_key(settings)
            )
        else:
            catalogue = tts_handler.get_kobold_qwen_voice_catalog(base_url)
        available = {
            str(item.get("id") or "").removesuffix(".wav").lower()
            for item in catalogue
            if str(item.get("type") or "").lower() != "preset"
        }
        if voice_key in available:
            verified.add(verified_key)
            return

        raise ValueError(
            guest_refusal
            or f"The speech server no longer has the Qwen voice '{requested_voice}'. "
            + (
                "Prepare it again in the Voice Library, then try again."
                if managed
                else "Add a voice with a recording in the Voice Library and prepare it for Qwen."
            )
        )
