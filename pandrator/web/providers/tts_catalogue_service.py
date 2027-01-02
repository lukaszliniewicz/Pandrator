"""TTS catalogue settings, credential, Manager and provider projection use cases."""

from __future__ import annotations

import hashlib
import json
import logging
from collections import OrderedDict
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from copy import deepcopy
from datetime import date, datetime, timezone
from itertools import count
from threading import Lock, Thread
from time import monotonic
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from pandrator.logic import tts_handler
from pandrator.logic.preset_voice_metadata import decorate_preset_voices
from pandrator.logic.speech_capabilities import decorate_service_capabilities
from pandrator.logic.tts_provider_policy import DEFAULT_TTS_SERVICE_ID, provider_policy
from pandrator.logic.tts_provider_profiles import (
    AUDIO_CPP_VOICE_DESIGN_MODELS,
    list_tts_provider_profiles,
)
from pandrator.logic.tts_service_catalogue import AUDIO_CPP_DEFAULT_MODEL
from pandrator.runtime import DataPaths

from ..access.contracts import AccessDenied
from ..accounts.actor_authorization import ActorAuthorizationDenied
from ..credentials.credentials import (
    TTS_SERVICE_ENVS,
    ProviderCredentialInput,
    ResolvedCredential,
    credential_backend,
    credential_reference_input,
    database_reference,
    redact_inline_secrets,
    redact_secret_text,
    resolve_provider_credentials,
    tts_service_credential_key,
)
from ..credentials.managed_services import (
    binding_for_provider,
    configured_tts_provider_ids,
    effective_tts_connection_mode,
)
from ..credentials.manager_proxy import LocalManagerProxy, ManagerProxyError
from ..db.database import Database
from ..db.models import Artifact
from ..ownership.credential_identity import credential_namespace
from ..ownership.settings_identity import settings_workspace_id, workspace_setting_in_workspace
from ..ownership.voice_identity import voice_creation_workspace
from ..ownership.voice_queries import voices_in_workspace
from ..settings.network_reach import workspace_reach_scope
from ..settings.settings_policy import BUILTIN_DEFAULTS
from .installed_speech_model import (
    SpeechVoiceNotChosen,
    choose_installed_model,
    installed_speech_models,
    last_used_models,
    names_no_model,
)
from .speech_catalogue_access import CatalogueChanged
from .speech_catalogue_projection import approved_tts_payload
from .tts_catalogue_projection import (
    MAX_TTS_DETAIL_MODEL_IDS,
    MAX_TTS_SERVICE_FILTER_IDS,
    TTS_CATALOGUE_VIEWS,
    TtsCatalogueServiceNotFoundError,
    _audio_cpp_static_model_catalog,
    _decorate_model_language_support,
    _filter_service_models,
    _project_compact_service,
    _slim_model_catalog,
    _speaks,
    _supports_parallel_cloud_synthesis,
    _use_installed_audio_cpp_models,
    normalize_service_id,
)
from .tts_provider_contracts import TtsCapabilities, TtsHealth, TtsProviderError

logger = logging.getLogger(__name__)

_CONNECTION_APPROVAL_SERVICE_FIELDS = frozenset(
    {"id", "name", "enabled", "models", "connection_mode"}
)


def _without_language_voices(settings: dict[str, Any]) -> dict[str, Any]:
    """Which voice speaks a language by default says nothing about a connection."""
    return {
        name: [
            {key: item for key, item in record.items() if key != "default_voices_by_language"}
            if isinstance(record, dict)
            else record
            for record in value
        ]
        if name in {"provider_configs", "service_configs"} and isinstance(value, list)
        else value
        for name, value in settings.items()
    }


class TtsCatalogueProviders(Protocol):
    def capabilities(self, service: dict[str, Any]) -> TtsCapabilities: ...

    def health(self, service: dict[str, Any]) -> TtsHealth: ...

    def enrich_catalog(
        self,
        service: dict[str, Any],
        *,
        api_key: str = "",
        before_io: Callable[[], None] | None = None,
    ) -> dict[str, Any]: ...


class TtsCatalogueService:
    """Read and enrich the UI-facing TTS service catalogue."""

    def __init__(
        self,
        database: Database,
        paths: DataPaths,
        providers: TtsCatalogueProviders,
        *,
        manager_bridge: LocalManagerProxy | None = None,
        _connection_config_cache: dict | None = None,
    ):
        self.database = database
        self.paths = paths
        self.providers = providers
        self._owns_manager_bridge = manager_bridge is None
        self.manager_bridge = LocalManagerProxy() if manager_bridge is None else manager_bridge
        self._native_discovery: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._health_observations: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        # Guards what the services answered, their models and their health, and
        # which of them are being asked again.
        self._answers_guard = Lock()
        self._asking: dict[str, Thread] = {}
        #: How many askings in the background have ended.
        self.askings_ended = 0
        # Each time the services are asked gets a number; per connection, the
        # number of the latest asking whose answer is kept, for its health and for
        # its models apart: an asking may end between the two.
        self._askings = count(1)
        self._answered_asking: OrderedDict[tuple[str, str], int] = OrderedDict()
        self._closed = False
        self._connection_config_cache = _connection_config_cache
        self._connection_cache_day: date | None = None

    # After this an answer still stands, until the service has been asked again.
    _ANSWER_SECONDS = 300.0
    _MAX_HEALTH_OBSERVATIONS = 128

    @staticmethod
    def _native_discovery_key(
        service: dict[str, Any],
        settings: dict[str, Any],
        api_key: str = "",
        *,
        workspace_id: str | None = None,
    ) -> str | None:
        service_id = normalize_service_id(service.get("id") or service.get("name"))
        if normalize_service_id(service.get("adapter")) != "audio_cpp" and service_id not in {
            "gemini",
            "vertex_ai",
        }:
            return None
        return TtsCatalogueService._health_observation_key(
            service, settings, api_key, workspace_id=workspace_id
        )

    @staticmethod
    def _health_observation_key(
        service: dict[str, Any],
        settings: dict[str, Any],
        api_key: str = "",
        *,
        workspace_id: str | None = None,
    ) -> str | None:
        """Fence an answer by provider, endpoint, settings, credential, and managed process."""
        service_id = normalize_service_id(service.get("id") or service.get("name"))
        if not service_id:
            return None
        managed = service.get("manager_service")
        # A connection of its own is not moved by what the Manager does with its copy.
        if service.get("connection_mode") != "managed_local" or not isinstance(managed, dict):
            managed = {}
        identity = {
            "workspace_id": workspace_id,
            "service_id": service_id,
            # An answer from before the Manager started or stopped it says nothing now.
            "managed_process": managed.get("process"),
            "managed_state": (managed.get("health") or {}).get("state"),
            "endpoint": str(service.get("api_base") or "").rstrip("/"),
            "connection_mode": service.get("connection_mode"),
            "settings": _without_language_voices(settings),
            "credential_hash": hashlib.sha256(api_key.encode()).hexdigest(),
            "adc_identity_hash": service.get("_adc_identity_hash", ""),
        }
        return hashlib.sha256(
            json.dumps(identity, sort_keys=True, default=str).encode()
        ).hexdigest()

    def _latest_asking(self, answer: str, key: str, asked: int | None) -> bool:
        """Whether nothing asked later has answered. Call with ``_answers_guard``."""
        asked = next(self._askings) if asked is None else asked
        place = (answer, key)
        if self._answered_asking.get(place, 0) > asked:
            return False
        self._answered_asking[place] = asked
        self._answered_asking.move_to_end(place)
        while len(self._answered_asking) > 2 * self._MAX_HEALTH_OBSERVATIONS:
            self._answered_asking.popitem(last=False)
        return True

    def _remember_health_observations(
        self,
        services: list[dict[str, Any]],
        keys: Sequence[str | None],
        sensitive_values: Sequence[Sequence[str]],
        asked: int | None = None,
    ) -> None:
        answered = monotonic()
        checked_at = datetime.now(timezone.utc).isoformat()
        with self._answers_guard:
            for service, key, values in zip(services, keys, sensitive_values, strict=True):
                if key is None:
                    continue
                reason = service.get("availability_reason")
                if isinstance(reason, str):
                    safe_reason = redact_secret_text(reason, tuple(values))
                    for value in values:
                        if value:
                            safe_reason = safe_reason.replace(value, "[REDACTED]")
                else:
                    safe_reason = None
                service["availability_reason"] = safe_reason
                observation = {
                    "online": service.get("online"),
                    "available": service.get("available"),
                    "availability_reason": safe_reason,
                    "health_checked_at": checked_at,
                }
                service["health_checked_at"] = checked_at
                if not self._latest_asking("health", key, asked):
                    continue
                self._health_observations[key] = (answered, observation)
                self._health_observations.move_to_end(key)
                discovery = self._native_discovery.get(key)
                learned = (service.get("catalogue") or {}).get("source") == "runtime"
                if discovery is not None and learned:
                    # Learned with this answer, so it stands as long as the answer does.
                    self._native_discovery[key] = (answered, discovery[1])
            while len(self._health_observations) > self._MAX_HEALTH_OBSERVATIONS:
                self._health_observations.popitem(last=False)

    def _apply_health_observations(
        self,
        services: list[dict[str, Any]],
        keys: Sequence[str | None],
    ) -> list[tuple[dict[str, Any], str]]:
        """Show what each service answered last; returns those to be asked again."""
        now = monotonic()
        due: list[tuple[dict[str, Any], str]] = []
        with self._answers_guard:
            for service, key in zip(services, keys, strict=True):
                if key is None:
                    service.update(
                        online=None,
                        available=None,
                        availability_reason=None,
                        health_checked_at=None,
                    )
                    continue
                cached = self._health_observations.get(key)
                if cached is None:
                    service.update(
                        online=None,
                        available=None,
                        availability_reason=None,
                        health_checked_at=None,
                    )
                    continue
                self._health_observations.move_to_end(key)
                service.update(deepcopy(cached[1]))
                if now - cached[0] >= self._ANSWER_SECONDS:
                    due.append((service, key))
        return due

    def _ask_again(
        self,
        due: list[tuple[dict[str, Any], str]],
        *,
        workspace_id: str | None,
        settings: tuple[dict[str, Any], int, dict[str, Any], int],
        allow_host_adc: bool,
    ) -> None:
        """Ask these services in the background; what they answered last stands meanwhile."""

        def still_wanted() -> None:
            # A connection that was changed or removed meanwhile is not called any more.
            if self._closed:
                raise CatalogueChanged()
            _, revision, _, default_revision = self._settings(workspace_id=workspace_id)
            if (revision, default_revision) != (settings[1], settings[3]):
                raise CatalogueChanged()

        def ask(service_id: str, key: str) -> None:
            try:
                self._build_services(
                    refresh=True,
                    selected=[service_id],
                    compact=False,
                    workspace_id=workspace_id,
                    settings_snapshot=settings,
                    allow_host_adc=allow_host_adc,
                    before_io=still_wanted,
                )
            except Exception:  # noqa: BLE001 - the last answer stands, and a later read asks again
                logger.debug("A speech service could not be asked again.", exc_info=True)
            finally:
                with self._answers_guard:
                    self._asking.pop(key, None)
                    self.askings_ended += 1

        for service, key in due:
            service_id = normalize_service_id(service.get("id") or service.get("name"))
            with self._answers_guard:
                if self._closed or key in self._asking:
                    continue
                thread = Thread(
                    target=ask, args=(service_id, key), name="speech-service-answer", daemon=True
                )
                self._asking[key] = thread
                thread.start()

    def _cached_native_discovery(self, key: str | None) -> dict[str, Any] | None:
        if key is None:
            return None
        with self._answers_guard:
            cached = self._native_discovery.get(key)
            if cached is None:
                return None
            now = monotonic()
            answer = self._health_observations.get(key)
            asked_again = answer is not None and now - answer[0] >= self._ANSWER_SECONDS
            if now - cached[0] >= self._ANSWER_SECONDS and not asked_again:
                del self._native_discovery[key]
                return None
            self._native_discovery.move_to_end(key)
            discovery = deepcopy(cached[1])
            if isinstance(discovery.get("catalogue"), dict):
                discovery["catalogue"]["source"] = "cache"
            return discovery

    @staticmethod
    def _catalogue_metadata(
        service: dict[str, Any],
        *,
        source: str = "configured",
        checked_at: str | None = None,
        complete: bool = False,
        error: str | None = None,
    ) -> dict[str, Any]:
        return {
            "source": source,
            "scope": "service",
            "service_id": normalize_service_id(service.get("id") or service.get("name")),
            "checked_at": checked_at,
            "complete": complete,
            "error": error,
        }

    def _mark_discovery_failure(
        self,
        service: dict[str, Any],
        key: str | None,
        error: object,
        api_key: str,
        asked: int | None = None,
    ) -> None:
        values = (api_key, str(service.get("credential_reference") or ""))
        safe_error = redact_secret_text(error, values)
        for value in values:
            if value:
                safe_error = safe_error.replace(value, "[REDACTED]")
        if service.get("voice_catalogue_warning"):
            service["voice_catalogue_warning"] = safe_error[:500]
        previous = service.get("catalogue") or {}
        service["catalogue"] = self._catalogue_metadata(
            service,
            source=previous.get("source", "configured"),
            checked_at=previous.get("checked_at"),
            error=safe_error[:500],
        )
        # Keep prior inventory and its original TTL, but never hide a failed
        # refresh behind the previous complete observation on the next read.
        with self._answers_guard:
            cached = self._native_discovery.get(key) if key else None
            if cached is not None and self._latest_asking("models", str(key), asked):
                cached[1]["catalogue"] = deepcopy(service["catalogue"])

    def _retain_native_discovery(
        self, key: str | None, catalogue: dict[str, Any], asked: int | None = None
    ) -> None:
        if key is None or catalogue.get("voice_catalogue_warning"):
            return
        # Availability belongs to the current manager/health projection, never
        # to retained model discovery. Native loaded flags remain model metadata.
        discovery = {
            name: deepcopy(value)
            for name, value in catalogue.items()
            if name
            not in {
                "available",
                "online",
                "availability_reason",
                "health_checked_at",
            }
        }
        with self._answers_guard:
            if not self._latest_asking("models", key, asked):
                return
            self._native_discovery[key] = (monotonic(), discovery)
            self._native_discovery.move_to_end(key)
            while len(self._native_discovery) > 64:
                self._native_discovery.popitem(last=False)

    def wait_for_answers(self, seconds: float = 60.0) -> None:
        """Wait for the services being asked in the background."""

        with self._answers_guard:
            asking = list(self._asking.values())
        end = monotonic() + seconds
        for thread in asking:
            thread.join(timeout=max(0.0, end - monotonic()))

    def close(self) -> None:
        """Stop asking services again, and retire the manager bridge created here."""

        with self._answers_guard:
            self._closed = True
            asking = list(self._asking.values())
        for thread in asking:
            # One that waits for a silent service longer than this does nothing afterwards.
            thread.join(timeout=5)
        if self._owns_manager_bridge:
            self.manager_bridge.close()

    def _connection_lookup_cache(self) -> dict | None:
        cache = self._connection_config_cache
        if cache is None:
            return None
        today = date.today()
        if today != self._connection_cache_day:
            cache.clear()
            self._connection_cache_day = today
        return cache

    def _settings(
        self,
        *,
        workspace_id: str | None = None,
        db_session: Session | None = None,
    ) -> tuple[dict[str, Any], int, dict[str, Any], int]:
        if db_session is not None:
            with db_session.no_autoflush:
                return self._settings_in_session(db_session, workspace_id=workspace_id)
        with self.database.snapshot_session() as db_session:
            return self._settings_in_session(db_session, workspace_id=workspace_id)

    @staticmethod
    def _settings_in_session(
        db_session: Session,
        *,
        workspace_id: str | None,
    ) -> tuple[dict[str, Any], int, dict[str, Any], int]:
        workspace_id = settings_workspace_id(db_session, workspace_id=workspace_id)
        connections = workspace_setting_in_workspace(db_session, workspace_id, "services.tts")
        defaults = workspace_setting_in_workspace(db_session, workspace_id, "defaults.tts")
        connection_value = (
            deepcopy(connections.value_json)
            if connections and isinstance(connections.value_json, dict)
            else {}
        )
        default_value = (
            deepcopy(defaults.value_json)
            if defaults and isinstance(defaults.value_json, dict)
            else {}
        )
        if not connection_value and isinstance(default_value.get("provider_configs"), list):
            connection_value = {"provider_configs": deepcopy(default_value["provider_configs"])}
        return (
            connection_value,
            connections.revision if connections else 0,
            default_value,
            defaults.revision if defaults else 0,
        )

    def _credential_details(
        self,
        service: dict[str, Any],
    ) -> tuple[str, str, str]:
        service_id = normalize_service_id(service.get("id") or service.get("name"))
        key_env = str(service.get("api_key_env") or TTS_SERVICE_ENVS.get(service_id, "")).strip()
        secret_reference = str(
            service.get("secret_ref") or database_reference(tts_service_credential_key(service_id))
        )
        return service_id, key_env, secret_reference

    def _decorate_credentials(
        self,
        service: dict[str, Any],
        *,
        resolved_credential: ResolvedCredential,
        allow_adc_network: bool = False,
        allow_host_adc: bool = True,
        before_io: Callable[[], None] | None = None,
    ) -> None:
        service_id, key_env, secret_reference = self._credential_details(service)
        service["credential_required"] = bool(
            service.get("credential_required")
            or str(service.get("kind") or "").casefold() == "commercial"
        )
        service.update(
            {
                "credential_configured": resolved_credential.configured,
                "credential_source": resolved_credential.source,
            }
        )
        service["credential_backend"] = credential_backend(secret_reference)
        service["credential_reference"] = credential_reference_input(secret_reference)
        if (
            service_id == "vertex_ai"
            and not service.get("credential_configured")
            and allow_host_adc
        ):
            if before_io is not None:
                before_io()
            try:
                import google.auth
                from google.auth.exceptions import DefaultCredentialsError

                options: dict[str, Any] = {
                    "scopes": ["https://www.googleapis.com/auth/cloud-platform"]
                }
                if not allow_adc_network:

                    def reject_adc_network(*_args: Any, **_kwargs: Any) -> Any:
                        raise DefaultCredentialsError(
                            "ADC network discovery is disabled for passive catalogue reads."
                        )

                    options["request"] = reject_adc_network
                elif before_io is not None:
                    from google.auth.transport.requests import Request

                    transport = Request()

                    def guarded_adc_request(*args: Any, **kwargs: Any) -> Any:
                        before_io()
                        return transport(*args, **kwargs)

                    options["request"] = guarded_adc_request
                credentials, project = google.auth.default(**options)
                if project or service.get("vertex_project"):
                    service["_google_project"] = str(service.get("vertex_project") or project)
                    service.update(
                        credential_configured=True,
                        credential_source="application_default",
                    )
                    identity = [
                        type(credentials).__name__,
                        project,
                        getattr(credentials, "refresh_token", None),
                        getattr(credentials, "service_account_email", None),
                        getattr(credentials, "quota_project_id", None),
                    ]
                    service["_adc_identity_hash"] = hashlib.sha256(
                        json.dumps(identity, default=str).encode()
                    ).hexdigest()
            except (AccessDenied, ActorAuthorizationDenied, CatalogueChanged):
                raise
            except Exception:  # noqa: BLE001 - absent ADC is a normal unconfigured state
                pass
        source = str(service.get("credential_source") or "").casefold()
        if source in {"database", "environment", "keyring", "file", "application_default"}:
            service["credential_origin"] = source
        elif source == "none" and service.get("credential_configured") is False:
            service["credential_origin"] = "unconfigured"
        else:
            service["credential_origin"] = "unknown"

    def _merge_remembered_google_voices(
        self,
        services: list[dict[str, Any]],
        credentials: list[ResolvedCredential],
        *,
        workspace_id: str | None = None,
        allow_host_adc: bool = True,
        allow_adc_network: bool = True,
        captured_public: bool = False,
        before_io: Callable[[], None] | None = None,
    ) -> None:
        """Keep created voices selectable after restart, within their Google scope."""
        from pandrator.logic.google_tts_audio import STRUCTURED_TTS_MODELS
        from pandrator.logic.google_voice_scope import google_voice_scope

        if not any(service.get("id") in {"gemini", "vertex_ai"} for service in services):
            return
        with self.database.session() as session:
            voices = voices_in_workspace(session, workspace_id=workspace_id)
            saved = [
                (voice.name, voice.language, voice.description, deepcopy(voice.metadata_json or {}))
                for voice in voices
            ]
        for service, credential in zip(services, credentials, strict=True):
            service_id = str(service.get("id") or "")
            if service_id not in {"gemini", "vertex_ai"}:
                continue
            service["managed_google_voice_ids"] = []
            if (
                service_id == "vertex_ai"
                and not credential.resolved_value()
                and (
                    not allow_host_adc
                    or not allow_adc_network
                    and not service.get("_google_project")
                )
            ):
                continue
            candidates = [
                item
                for item in saved
                if ((item[3].get("providers") or {}).get(service_id) or {}).get("resource_kind")
                == "designed_voice"
            ]
            if not candidates:
                continue
            try:
                scope = google_voice_scope(
                    service_id,
                    service,
                    credential.resolved_value(),
                    allow_host_adc=allow_host_adc and not captured_public,
                    before_io=before_io,
                )
            except (ValueError, RuntimeError):
                continue
            catalogues = deepcopy(service.get("voice_catalogues") or {})
            metadata = deepcopy(service.get("voice_metadata") or {})
            for name, language, description, voice_metadata in candidates:
                registration = (voice_metadata.get("providers") or {}).get(service_id) or {}
                if (
                    registration.get("resource_kind") != "designed_voice"
                    or registration.get("status") != "ready"
                    or registration.get("scope_fingerprint") != scope["fingerprint"]
                ):
                    continue
                identifier = str(registration.get("voice_id") or "")
                if not identifier.startswith("voice_"):
                    continue
                # Google extends storage after each use. A discovery response
                # may therefore report a later expiry than the creation receipt.
                expiry = next(
                    (
                        metadata.get(f"{model}:{identifier}", {}).get("expire_time")
                        for model in STRUCTURED_TTS_MODELS
                        if metadata.get(f"{model}:{identifier}", {}).get("expire_time")
                    ),
                    registration.get("expire_time"),
                )
                if expiry:
                    try:
                        expires_at = datetime.fromisoformat(str(expiry).replace("Z", "+00:00"))
                        if expires_at.tzinfo and expires_at <= datetime.now(timezone.utc):
                            continue
                    except ValueError:
                        pass
                service["managed_google_voice_ids"].append(identifier)
                for model in service.get("models", []):
                    if model not in STRUCTURED_TTS_MODELS:
                        continue
                    catalogues[model] = list(
                        dict.fromkeys(
                            [
                                *catalogues.get(model, service.get("voices") or []),
                                identifier,
                            ]
                        )
                    )
                    metadata[f"{model}:{identifier}"] = {
                        **metadata.get(f"{model}:{identifier}", {}),
                        "id": identifier,
                        "display_name": name,
                        "description": description or "",
                        "language_code": language or "",
                        "type": "prompted",
                        "model": model,
                        **({"expire_time": expiry} if expiry else {}),
                    }
            service["voice_catalogues"] = catalogues
            service["voice_metadata"] = metadata

    def _refresh(
        self,
        services: list[dict[str, Any]],
        *,
        resolved_api_keys: Sequence[str],
        discovery_keys: Sequence[str | None] = (),
        asked: int | None = None,
        before_io: Callable[[], None] | None = None,
        allow_host_adc: bool = True,
    ) -> None:
        def probe(service: dict[str, Any]) -> TtsHealth:
            if before_io is not None:
                before_io()
            if service.get("connection_mode") == "managed_local":
                managed = service.get("manager_service")
                endpoint = (
                    str(managed.get("endpoint") or "").strip() if isinstance(managed, dict) else ""
                )
                if not endpoint:
                    return TtsHealth(
                        False,
                        False,
                        str(
                            service.get("availability_reason")
                            or "The selected manager-owned service is not available."
                        ),
                    )
            try:
                return self.providers.health(service)
            except TtsProviderError as error:
                return TtsHealth(False, False, str(error))

        with ThreadPoolExecutor(max_workers=min(12, max(1, len(services)))) as executor:
            states = [
                future.result()
                for future in [
                    executor.submit(copy_context().run, probe, service) for service in services
                ]
            ]
        online_services: list[tuple[int, dict[str, Any], str]] = []
        for index, (service, state) in enumerate(zip(services, states, strict=True)):
            service.update(
                {
                    "online": state.online,
                    "available": state.available,
                    "availability_reason": state.reason,
                }
            )
            if state.online is False:
                continue

            api_key = str(resolved_api_keys[index] or "") if index < len(resolved_api_keys) else ""
            if (
                normalize_service_id(service.get("id") or service.get("name")) == "vertex_ai"
                and not allow_host_adc
                and not api_key
            ):
                continue
            online_services.append((index, service, api_key))

        def enrich(
            item: tuple[int, dict[str, Any], str],
        ) -> tuple[dict[str, Any] | None, TtsProviderError | None]:
            _index, service, api_key = item
            if before_io is not None:
                before_io()
            try:
                service_id = normalize_service_id(service.get("id") or service.get("name"))
                native_base = {
                    "gemini": tts_handler.GEMINI_AUDIO_BASE_URL,
                    "vertex_ai": "https://aiplatform.googleapis.com",
                }.get(service_id)
                if (
                    before_io is not None
                    and native_base is not None
                    and str(service.get("api_base") or "").rstrip("/") == native_base
                ):
                    return self.providers.enrich_catalog(
                        service, api_key=api_key, before_io=before_io
                    ), None
                return self.providers.enrich_catalog(service, api_key=api_key), None
            except TtsProviderError as error:
                return None, error

        if not online_services:
            return
        with ThreadPoolExecutor(max_workers=min(12, len(online_services))) as executor:
            enrichments = [
                future.result()
                for future in [
                    executor.submit(copy_context().run, enrich, item) for item in online_services
                ]
            ]
        for (_index, service, api_key), (catalogue, error) in zip(
            online_services,
            enrichments,
            strict=True,
        ):
            key = discovery_keys[_index] if _index < len(discovery_keys) else None
            if before_io is not None:
                before_io()
            unknown_online = service.get("online") is None
            if error is not None:
                self._mark_discovery_failure(service, key, error, api_key, asked)
                if unknown_online:
                    service["online"] = False
                    service["availability_reason"] = str(
                        (service.get("catalogue") or {}).get("error") or ""
                    )
            elif catalogue is not None:
                # Inventory must not replace the independent health observation.
                discovery = {
                    name: value
                    for name, value in catalogue.items()
                    if name
                    not in {
                        "available",
                        "online",
                        "availability_reason",
                        "health_checked_at",
                    }
                }
                service.update(discovery)
                warning = catalogue.get("voice_catalogue_warning")
                if warning:
                    # An optional voice-list warning is not a synthesis outage.
                    self._mark_discovery_failure(service, key, warning, api_key, asked)
                else:
                    if unknown_online and catalogue:
                        service["online"] = True
                    service["catalogue"] = self._catalogue_metadata(
                        service,
                        source="runtime",
                        checked_at=datetime.now(timezone.utc).isoformat(),
                        complete=True,
                    )
                    discovery["catalogue"] = deepcopy(service["catalogue"])
                    self._retain_native_discovery(key, discovery, asked)

    def _project_manager(
        self,
        services: list[dict[str, Any]],
        *,
        configured_provider_ids: frozenset[str],
        inspect_inventory: bool = True,
    ) -> dict[str, Any]:
        summary: dict[str, Any] = {
            "configured": self.manager_bridge.configured,
            "available": False,
        }
        for service in services:
            service["connection_mode"] = effective_tts_connection_mode(
                service,
                configured_provider_ids=configured_provider_ids,
                manager_configured=self.manager_bridge.configured,
            )
        if not inspect_inventory:
            summary["available"] = None
            return summary
        try:
            inventory = self.manager_bridge.inventory()
        except ManagerProxyError as error:
            summary["error"] = {
                "code": error.code,
                "message": str(error),
            }
            for service in services:
                if binding_for_provider(service.get("id")) is not None:
                    service["manager_available"] = False
                    if service.get("connection_mode") == "managed_local":
                        service.update(
                            {
                                "online": False,
                                "available": False,
                                "availability_reason": str(error),
                            }
                        )
            return summary

        summary.update(
            {
                "available": True,
                "status": inventory.get("status") or {},
            }
        )
        components = {
            str((item.get("definition") or {}).get("id") or ""): item
            for item in inventory.get("components") or []
            if isinstance(item, dict)
        }
        managed_services = {
            str(item.get("id") or ""): item
            for item in inventory.get("services") or []
            if isinstance(item, dict)
        }
        for service in services:
            binding = binding_for_provider(service.get("id"))
            if binding is None:
                continue
            component = components.get(binding.component_id, {})
            definition = component.get("definition") or {}
            inspection = component.get("inspection") or {}
            managed = managed_services.get(binding.service_id)
            connection_mode = str(service["connection_mode"])
            service.update(
                {
                    "connection_mode": connection_mode,
                    "manager_available": True,
                    "manager_component_id": binding.component_id,
                    "manager_component_state": str(inspection.get("state") or "unknown"),
                    "manager_supported_actions": list(definition.get("supported_actions") or []),
                    "managed_service_id": binding.service_id,
                    "manager_service": managed,
                    "manager_endpoint_read_only": (connection_mode == "managed_local"),
                }
            )
            if connection_mode != "managed_local":
                continue
            installed = inspection.get("installed_model_ids")
            if binding.component_id == "audio_cpp" and isinstance(installed, list):
                # Private to _build_services, which pops it before anything reads the row.
                service["_installed_model_ids"] = [str(item) for item in installed]
            if managed is None or not str(managed.get("endpoint") or "").strip():
                service.update(
                    {
                        "online": False,
                        "available": False,
                        "availability_reason": (
                            "The selected manager-owned service is not available."
                        ),
                    }
                )
                continue
            service["api_base"] = str(managed["endpoint"]).rstrip("/")
        return summary

    def previews(self, *, workspace_id: str | None = None) -> list[dict[str, Any]]:
        previews: list[dict[str, Any]] = []
        with self.database.session() as db_session:
            workspace = voice_creation_workspace(db_session, workspace_id=workspace_id)
            preview_artifacts = db_session.execute(
                select(
                    Artifact.id,
                    Artifact.relative_path,
                    Artifact.updated_at,
                    *(
                        Artifact.metadata_json[key].label(key)
                        for key in ("voice", "service_id", "model", "language", "preview_text")
                    ),
                )
                .where(
                    Artifact.workspace_id == workspace.id,
                    Artifact.role == "tts_voice_preview",
                    Artifact.state == "current",
                    Artifact.metadata_json["voice"].as_string().is_not(None),
                    Artifact.metadata_json["voice"].as_string() != "",
                )
                .order_by(Artifact.updated_at.desc())
            ).all()
            for artifact in preview_artifacts:
                if not artifact.voice:
                    continue
                try:
                    if not self.paths.managed_path(artifact.relative_path).is_file():
                        continue
                except ValueError:
                    continue
                previews.append(
                    {
                        "artifact_id": artifact.id,
                        "service_id": str(artifact.service_id or ""),
                        "model": str(artifact.model or ""),
                        "voice": str(artifact.voice or ""),
                        "language": str(artifact.language or ""),
                        "preview_text": str(artifact.preview_text or ""),
                        "updated_at": artifact.updated_at.isoformat(),
                    }
                )
        return previews

    def snapshot(
        self,
        *,
        refresh: bool = False,
        view: str = "full",
        service_ids: Sequence[str] | None = None,
        include_profiles: bool = True,
        workspace_id: str | None = None,
        settings_snapshot: tuple[dict[str, Any], int, dict[str, Any], int] | None = None,
        approved_only: bool = False,
        allow_host_adc: bool = True,
        before_io: Callable[[], None] | None = None,
    ) -> tuple[dict[str, Any], int]:
        """Return the UI-facing TTS catalogue.

        ``view="compact"`` is an opt-in slim projection for the session view:
        it skips the audio.cpp static model-catalogue merge, the provider
        profile deepcopy and the preview query, slims each service's
        ``model_catalog`` to chooser-grade entries (id/label/family/
        voice_mode/supported_languages/language_support) while keeping ``voice_metadata``
        verbatim, and projects each service onto
        :data:`COMPACT_TTS_SERVICE_FIELDS`. The default ``"full"`` view is
        unchanged for legacy and MCP consumers. ``service_ids`` restricts
        the payload to selected services (matched by id or name) before any
        refresh probing happens. ``include_profiles=False`` omits only the
        provider profiles from the full view without building their deepcopy.
        What a service answered last, its models and its health, is kept within this
        process, fenced by settings and endpoint identity. A read that finds an
        answer older than five minutes shows it and has the service asked again in
        the background; it never waits for a service.
        """
        if view not in TTS_CATALOGUE_VIEWS:
            raise ValueError("Unknown TTS catalogue view. Use 'full' or 'compact'.")
        selected = self._normalize_service_selection(service_ids)
        compact = view == "compact"
        (
            services,
            manager,
            connection_value,
            revision,
            default_value,
            default_revision,
            resolved_credentials,
        ) = self._build_services(
            refresh=refresh,
            selected=selected,
            compact=compact or approved_only,
            workspace_id=workspace_id,
            settings_snapshot=settings_snapshot,
            approved_only=approved_only,
            allow_host_adc=allow_host_adc,
            before_io=before_io,
        )
        if approved_only:
            payload = approved_tts_payload(
                {
                    "view": "compact" if compact else "full",
                    "revision": revision,
                    "default_service": str(
                        default_value.get("service") or BUILTIN_DEFAULTS["tts"]["service"]
                    ),
                    "recommended_service": DEFAULT_TTS_SERVICE_ID,
                    "default_revision": default_revision,
                    "default_value": default_value,
                    "services": services,
                }
            )
            if before_io is not None:
                before_io()
            return payload, revision
        if compact:
            payload = {
                "view": "compact",
                "revision": revision,
                "default_service": str(
                    default_value.get("service") or BUILTIN_DEFAULTS["tts"]["service"]
                ),
                "recommended_service": DEFAULT_TTS_SERVICE_ID,
                "default_revision": default_revision,
                "services": redact_inline_secrets(
                    [_project_compact_service(service) for service in services]
                ),
                "manager": manager,
            }
            if before_io is not None:
                before_io()
            return payload, revision
        payload = {
            "value": redact_inline_secrets(connection_value),
            "revision": revision,
            "default_value": redact_inline_secrets(default_value),
            "recommended_service": DEFAULT_TTS_SERVICE_ID,
            "default_service": str(
                default_value.get("service") or BUILTIN_DEFAULTS["tts"]["service"]
            ),
            "default_revision": default_revision,
            "builtin_defaults": redact_inline_secrets(BUILTIN_DEFAULTS["tts"]),
            "services": redact_inline_secrets(services),
            "previews": self.previews(workspace_id=workspace_id),
            "manager": manager,
        }
        if include_profiles:
            payload["profiles"] = redact_inline_secrets(list_tts_provider_profiles())
        if before_io is not None:
            before_io()
        return payload, revision

    def internal_catalog(
        self,
        *,
        workspace_id: str | None = None,
        settings_snapshot: tuple[dict[str, Any], int, dict[str, Any], int] | None = None,
        approved_only: bool = False,
        include_previews: bool = True,
        allow_host_adc: bool = True,
        before_io: Callable[[], None] | None = None,
    ) -> tuple[dict[str, Any], int]:
        """Return built services for trusted callers that project before answering.

        This read makes no deep copies and applies no secret redaction. Callers
        must select named, harmless fields before any value reaches an answer.
        """
        (
            services,
            _manager,
            _connection_value,
            revision,
            _default_value,
            _default_revision,
            _resolved_credentials,
        ) = self._build_services(
            refresh=False,
            selected=None,
            compact=False,
            workspace_id=workspace_id,
            settings_snapshot=settings_snapshot,
            approved_only=approved_only,
            allow_host_adc=allow_host_adc,
            before_io=before_io,
        )
        return (
            {
                "services": services,
                "previews": (
                    self.previews(workspace_id=workspace_id)
                    if include_previews and not approved_only
                    else []
                ),
            },
            revision,
        )

    def service_detail(
        self,
        service_id: str,
        *,
        refresh: bool = False,
        models: Sequence[str] | None = None,
        workspace_id: str | None = None,
        settings_snapshot: tuple[dict[str, Any], int, dict[str, Any], int] | None = None,
        approved_only: bool = False,
        allow_host_adc: bool = True,
        before_io: Callable[[], None] | None = None,
    ) -> tuple[dict[str, Any], int]:
        """Return the full catalogue entry for one selected service.

        The returned ``service`` entry is identical to the matching entry of
        the full collection view, so detail consumers can merge it over slim
        compact rows. ``models`` optionally restricts the heavy per-model
        maps (model_catalog, voice_catalogues, voice_metadata) to the chosen
        models so callers never ship all 127 audio.cpp records; id lists and
        defaults stay whole. Server-side limit: the full heavy catalogue is
        still built and then filtered, so this pass wins transfer bytes, not
        server build cost. Unknown ids raise
        :class:`TtsCatalogueServiceNotFoundError`; unknown models raise
        :class:`TtsCatalogueModelNotFoundError`.
        """
        normalized = normalize_service_id(service_id)
        if not normalized or len(normalized) > 64:
            raise ValueError("A TTS service id must be 1 to 64 characters.")
        selected_models = self._normalize_model_selection(models)
        (
            services,
            _manager,
            _connection_value,
            revision,
            default_value,
            default_revision,
            _resolved_credentials,
        ) = self._build_services(
            refresh=refresh,
            selected=[normalized],
            compact=approved_only,
            workspace_id=workspace_id,
            settings_snapshot=settings_snapshot,
            approved_only=approved_only,
            allow_host_adc=allow_host_adc,
            before_io=before_io,
        )
        if not services:  # pragma: no cover - _build_services raises first
            raise TtsCatalogueServiceNotFoundError([service_id])
        service = services[0]
        if approved_only:
            payload = approved_tts_payload(
                {
                    "view": "detail",
                    "revision": revision,
                    "default_service": str(
                        default_value.get("service") or BUILTIN_DEFAULTS["tts"]["service"]
                    ),
                    "default_revision": default_revision,
                    "default_value": default_value,
                    "recommended_service": DEFAULT_TTS_SERVICE_ID,
                    "service": service,
                    **({"selected_models": selected_models} if selected_models is not None else {}),
                },
                selected_models=selected_models,
            )
            if before_io is not None:
                before_io()
            return payload, revision
        if selected_models is not None:
            service = _filter_service_models(service, selected_models, service_id=normalized)
        payload: dict[str, Any] = {
            "view": "detail",
            "revision": revision,
            "default_service": str(
                default_value.get("service") or BUILTIN_DEFAULTS["tts"]["service"]
            ),
            "recommended_service": DEFAULT_TTS_SERVICE_ID,
            "default_revision": default_revision,
            "service": redact_inline_secrets(service),
        }
        if selected_models is not None:
            payload["selected_models"] = selected_models
        if before_io is not None:
            before_io()
        return payload, revision

    @staticmethod
    def _normalize_model_selection(
        models: Sequence[str] | None,
    ) -> list[str] | None:
        if models is None:
            return None
        selected: list[str] = []
        for raw in models:
            model_id = str(raw or "").strip()
            if not model_id or len(model_id) > 256:
                raise ValueError("Each selected TTS model id must be 1 to 256 characters.")
            if model_id not in selected:
                selected.append(model_id)
        if not selected:
            raise ValueError("Select at least one TTS model.")
        if len(selected) > MAX_TTS_DETAIL_MODEL_IDS:
            raise ValueError(f"Select at most {MAX_TTS_DETAIL_MODEL_IDS} TTS models per request.")
        return selected

    def _normalize_service_selection(
        self,
        service_ids: Sequence[str] | None,
    ) -> list[str] | None:
        if service_ids is None:
            return None
        selected: list[str] = []
        for raw in service_ids:
            normalized = normalize_service_id(raw)
            if not normalized or len(normalized) > 64:
                raise ValueError("Each TTS service filter id must be 1 to 64 characters.")
            if normalized not in selected:
                selected.append(normalized)
        if len(selected) > MAX_TTS_SERVICE_FILTER_IDS:
            raise ValueError(
                f"Select at most {MAX_TTS_SERVICE_FILTER_IDS} TTS services per request."
            )
        return selected

    @staticmethod
    def _apply_service_selection(
        services: list[dict[str, Any]],
        selected: Sequence[str],
    ) -> list[dict[str, Any]]:
        wanted = set(selected)
        filtered = [
            service
            for service in services
            if normalize_service_id(service.get("id") or service.get("name")) in wanted
            or normalize_service_id(service.get("name")) in wanted
        ]
        found = {
            normalize_service_id(service.get("id") or service.get("name")) for service in filtered
        } | {normalize_service_id(service.get("name")) for service in filtered}
        missing = [item for item in selected if item not in found]
        if missing:
            raise TtsCatalogueServiceNotFoundError(missing)
        return filtered

    def _base_services(
        self,
        connection_value,
        default_value,
        *,
        selected,
        approved_only=False,
        refresh=False,
        before_io=None,
        _service_config_cache=None,
    ):
        settings = {**default_value, **connection_value}
        if approved_only and _service_config_cache is not None:
            service_configs = tts_handler.get_service_configs(
                settings,
                _cache=_service_config_cache,
                _fields=_CONNECTION_APPROVAL_SERVICE_FIELDS,
            )
        else:
            service_configs = tts_handler.get_service_configs(settings)
        services = [dict(item) for item in service_configs]
        configured = configured_tts_provider_ids(default_value, connection_value)
        if approved_only:
            # The trusted builder omits enabled from its normalized records.
            # Retain the captured configuration's explicit visibility decision.
            effective_settings = {**default_value, **connection_value}
            enabled = {}
            for key in ("provider_configs", "service_configs"):
                records = effective_settings.get(key)
                if isinstance(records, list):
                    for record in records:
                        if isinstance(record, dict):
                            identifier = normalize_service_id(
                                record.get("id") or record.get("name") or record.get("provider")
                            )
                            if identifier:
                                enabled[identifier] = record.get("enabled") is not False
            services = [
                service
                for service in services
                if enabled.get(normalize_service_id(service.get("id") or service.get("name")), True)
                and service.get("enabled") is not False
                and (
                    normalize_service_id(service.get("id") or service.get("name")) in configured
                    or effective_tts_connection_mode(
                        service,
                        configured_provider_ids=configured,
                        manager_configured=self.manager_bridge.configured,
                    )
                    == "managed_local"
                )
            ]
        if selected is not None:
            services = self._apply_service_selection(services, selected)
        if (
            refresh
            and before_io is not None
            and selected is not None
            and len(services) > MAX_TTS_SERVICE_FILTER_IDS
        ):
            raise ValueError("Select at most 20 TTS services per refresh.")
        if before_io is not None:
            before_io()
        if approved_only:
            for service in services:
                service.update(online=None, available=None, health_checked_at=None)
        manager = self._project_manager(
            services, configured_provider_ids=configured, inspect_inventory=not approved_only
        )
        return services, manager

    def _build_services(
        self,
        *,
        refresh: bool,
        selected: Sequence[str] | None,
        compact: bool,
        workspace_id: str | None = None,
        settings_snapshot: tuple[dict[str, Any], int, dict[str, Any], int] | None = None,
        approved_only: bool = False,
        allow_host_adc: bool = True,
        before_io: Callable[[], None] | None = None,
    ) -> tuple[
        list[dict[str, Any]],
        dict[str, Any],
        dict[str, Any],
        int,
        dict[str, Any],
        int,
        list[ResolvedCredential],
    ]:
        if settings_snapshot is not None:
            if workspace_id is None:
                raise ValueError("Captured TTS settings require a workspace.")
            connection_value, revision, default_value, default_revision = deepcopy(
                settings_snapshot
            )
        else:
            with self.database.snapshot_session() as session:
                workspace_id = voice_creation_workspace(session, workspace_id=workspace_id).id
            connection_value, revision, default_value, default_revision = self._settings(
                workspace_id=workspace_id
            )
        services, manager = self._base_services(
            connection_value,
            default_value,
            selected=selected,
            approved_only=approved_only,
            refresh=refresh,
            before_io=before_io,
        )
        if approved_only:
            for service in services:
                service.update(
                    provider_policy(normalize_service_id(service.get("id") or service.get("name")))
                )
                _decorate_model_language_support(service)
                decorate_preset_voices(service)
            return (
                services,
                manager,
                connection_value,
                revision,
                default_value,
                default_revision,
                [],
            )
        credential_inputs: list[ProviderCredentialInput] = []
        for service in services:
            service_id, key_env, secret_reference = self._credential_details(service)
            credential_inputs.append((service_id, secret_reference, key_env, True))
        if before_io is not None:
            before_io()
        resolved_credentials = resolve_provider_credentials(
            self.database,
            self.paths,
            credential_inputs,
            workspace_id=workspace_id,
        )
        if before_io is not None:
            before_io()
        for service, credential in zip(services, resolved_credentials, strict=True):
            self._decorate_credentials(
                service,
                resolved_credential=credential,
                allow_adc_network=refresh,
                allow_host_adc=allow_host_adc,
                before_io=before_io,
            )
        discovery_keys = [
            self._native_discovery_key(
                service,
                {**default_value, **connection_value},
                credential.resolved_value(),
                workspace_id=workspace_id,
            )
            for service, credential in zip(services, resolved_credentials, strict=True)
        ]
        health_keys = [
            self._health_observation_key(
                service,
                {**default_value, **connection_value},
                credential.resolved_value(),
                workspace_id=workspace_id,
            )
            for service, credential in zip(services, resolved_credentials, strict=True)
        ]
        settled_defaults: list[tuple[dict[str, Any], str]] = []
        installed_by_service: list[tuple[dict[str, Any], list[str], str, str]] = []
        for service, discovery_key in zip(
            services,
            discovery_keys,
            strict=True,
        ):
            # Configured rows cannot assert a successful runtime discovery.
            service["catalogue"] = self._catalogue_metadata(service)
            if normalize_service_id(service.get("adapter")) == "audio_cpp":
                if not compact:
                    service["model_catalog"] = _audio_cpp_static_model_catalog(service)
            configured_default = str(service.get("default_model") or "").strip()
            configured_default_voice = str(service.get("default_voice") or "").strip()
            installed_models = service.pop("_installed_model_ids", None)
            if isinstance(installed_models, list):
                installed_by_service.append(
                    (
                        service,
                        installed_models,
                        configured_default,
                        configured_default_voice,
                    )
                )
            if (
                isinstance(installed_models, list)
                and service.get("default_model") == AUDIO_CPP_DEFAULT_MODEL
                and AUDIO_CPP_DEFAULT_MODEL not in installed_models
            ):
                settled_defaults.append(
                    (service, self._installed_default(installed_models, workspace_id=workspace_id))
                )
            discovery = self._cached_native_discovery(discovery_key)
            if discovery is not None:
                if compact and "model_catalog" in discovery:
                    # Choosers retain the native IDs/modes without importing
                    # full discovery records into their compact model metadata.
                    discovery["model_catalog"] = _slim_model_catalog(discovery)
                service.update(discovery)
            if isinstance(installed_models, list):
                # The Manager knows what is installed; the server adds the details.
                _use_installed_audio_cpp_models(
                    service,
                    installed_models,
                    compact=compact,
                    default_model=configured_default,
                    default_voice=configured_default_voice,
                )
            service.pop("_adc_identity_hash", None)
            service_id = normalize_service_id(service.get("id") or service.get("name"))
            service["supports_parallel_synthesis"] = _supports_parallel_cloud_synthesis(service)
            if service_id in {"xtts", "gemini", "vertex_ai"}:
                capabilities = self.providers.capabilities(service)
                service["supports_dynamic_catalog"] = capabilities.dynamic_catalog
                if service_id == "xtts":
                    service["supports_model_upload"] = capabilities.model_upload
        if refresh:
            asked = next(self._askings)
            with workspace_reach_scope(self.database, workspace_id):
                self._refresh(
                    services,
                    resolved_api_keys=[
                        resolved.resolved_value() for resolved in resolved_credentials
                    ],
                    discovery_keys=discovery_keys,
                    asked=asked,
                    before_io=before_io,
                    allow_host_adc=allow_host_adc,
                )
            for (
                service,
                installed_models,
                configured_default,
                configured_default_voice,
            ) in installed_by_service:
                _use_installed_audio_cpp_models(
                    service,
                    installed_models,
                    compact=compact,
                    default_model=configured_default,
                    default_voice=configured_default_voice,
                )
            if before_io is not None:
                before_io()
            self._remember_health_observations(
                services,
                health_keys,
                [
                    tuple(
                        value
                        for value in (
                            credential.resolved_value(),
                            str(service.get("credential_reference") or ""),
                        )
                        if value
                    )
                    for service, credential in zip(services, resolved_credentials, strict=True)
                ],
                asked,
            )
        else:
            due = self._apply_health_observations(services, health_keys)
            if due:
                self._ask_again(
                    due,
                    workspace_id=workspace_id,
                    settings=deepcopy(
                        (connection_value, revision, default_value, default_revision)
                    ),
                    allow_host_adc=allow_host_adc,
                )
        for service, model in settled_defaults:
            # What a project that names no model would use, or nothing if that is
            # not clear. Discovery would name the first model it found.
            service["default_model"] = model
            service["default_voice"] = str((service.get("default_voices") or {}).get(model) or "")
        if before_io is not None:
            before_io()
        self._merge_remembered_google_voices(
            services,
            resolved_credentials,
            workspace_id=workspace_id,
            allow_host_adc=allow_host_adc,
            allow_adc_network=refresh or settings_snapshot is None,
            captured_public=settings_snapshot is not None,
            before_io=before_io,
        )
        for service in services:
            service.pop("_google_project", None)
            service.update(
                provider_policy(normalize_service_id(service.get("id") or service.get("name")))
            )
            _decorate_model_language_support(service)
            decorate_preset_voices(service)
            decorate_service_capabilities(service)
        if compact:
            # Slim after refresh so live discovered records feed the chooser
            # with the same record-over-builtin precedence as the full view.
            for service in services:
                service["model_catalog"] = _slim_model_catalog(service)
        return (
            services,
            manager,
            connection_value,
            revision,
            default_value,
            default_revision,
            resolved_credentials,
        )

    def _installed_default(self, installed: Sequence[str], *, workspace_id: str | None) -> str:
        speakers = [model for model in installed if _speaks(model)]
        with self.database.snapshot_session() as session:
            scope_id = settings_workspace_id(session, workspace_id=workspace_id)
            try:
                return choose_installed_model(
                    speakers, last_used=lambda: last_used_models(session, scope_id)
                ).model
            except SpeechVoiceNotChosen:
                return ""

    def audition_model(
        self, service_id: str, *, has_voice: bool, workspace_id: str | None = None
    ) -> str | None:
        """The model for an audition that names none, chosen as a narration chooses it.

        None leaves the service's own default. Asks the Manager, so call it
        outside a transaction. Raises ``SpeechVoiceNotChosen``.
        """
        if not self.manager_bridge.configured:
            return None
        connection_value, _, default_value, _ = self._settings(workspace_id=workspace_id)
        settings = {**default_value, **connection_value}
        service = tts_handler.get_service_config(settings, service_id)
        if service is None or not names_no_model(
            {key: value for key, value in settings.items() if key not in {"model", "xtts_model"}},
            service,
        ):
            return None
        chosen = str(default_value.get("model") or default_value.get("xtts_model") or "").strip()
        named = default_value.get("service") or DEFAULT_TTS_SERVICE_ID
        if chosen and normalize_service_id(named) == "audio_cpp":
            # The workspace names one, as a narration would find.
            return chosen
        with self.database.snapshot_session() as session:
            scope_id = settings_workspace_id(session, workspace_id=workspace_id)
            if not credential_namespace(session, scope_id).legacy_host_access:
                # Only the owner's own workspace may use the managed services.
                return None
        installed = installed_speech_models(self.manager_bridge)
        if installed is None:
            return None
        with self.database.snapshot_session() as session:
            voices = service.get("default_voices")
            return choose_installed_model(
                installed,
                default_has_voice=has_voice
                or (isinstance(voices, dict) and bool(voices.get(AUDIO_CPP_DEFAULT_MODEL))),
                last_used=lambda: last_used_models(session, scope_id),
            ).model

    def preview_settings(
        self,
        service_id: str,
        *,
        model: str | None,
        voice: str | None,
        language: str | None,
        generation_prompt: str | None = None,
        seed: int | None = None,
        preserve_blank_voice: bool = False,
        workspace_id: str | None = None,
        db_session: Session | None = None,
    ) -> dict[str, Any] | None:
        connection_value, _, default_value, _ = self._settings(
            workspace_id=workspace_id, db_session=db_session
        )
        service_config_cache = self._connection_lookup_cache() if db_session is not None else None
        service_settings = {**default_value, **connection_value}
        if service_config_cache is None:
            service = tts_handler.get_service_config(service_settings, service_id)
        else:
            service = tts_handler.get_service_config(
                service_settings,
                service_id,
                _cache=service_config_cache,
                _model_catalog_id=model,
            )
        if service is None:
            return None
        resolved_id = normalize_service_id(service.get("id") or service_id)
        if db_session is None:
            with self.database.snapshot_session() as scope_session:
                scope_id = settings_workspace_id(scope_session, workspace_id=workspace_id)
                legacy = credential_namespace(scope_session, scope_id).legacy_host_access
        else:
            scope_id = settings_workspace_id(db_session, workspace_id=workspace_id)
            legacy = credential_namespace(db_session, scope_id).legacy_host_access
        if not legacy:
            # Use the same passive approval policy as the Member catalogue.
            if service_config_cache is None:
                approved, _manager = self._base_services(
                    connection_value, default_value, selected=None, approved_only=True
                )
            else:
                approved, _manager = self._base_services(
                    connection_value,
                    default_value,
                    selected=None,
                    approved_only=True,
                    _service_config_cache=service_config_cache,
                )
            visible = next(
                (item for item in approved if normalize_service_id(item.get("id")) == resolved_id),
                None,
            )
            if visible is None:
                return None
            approved_models = visible.get("models")
            if model and (not isinstance(approved_models, list) or model not in approved_models):
                raise ValueError("The selected preview model is not configured in this workspace.")
        resolved_adapter = str(service.get("adapter") or "").strip().casefold()
        is_audio_cpp = resolved_adapter == "audio_cpp" or resolved_id in {
            "audio_cpp",
            "audio_cpp_experimental",
        }
        resolved_model = model or str(service.get("default_model") or "")
        model_voice_mode = (
            str(
                tts_handler._audio_cpp_model_metadata(resolved_model, service).get("voice_mode")
                or ""
            )
            .strip()
            .lower()
        )
        raw_default_voices = service.get("default_voices")
        default_voices = raw_default_voices if isinstance(raw_default_voices, dict) else {}
        if (
            preserve_blank_voice
            and is_audio_cpp
            and resolved_model.strip().casefold()
            in {item.casefold() for item in AUDIO_CPP_VOICE_DESIGN_MODELS}
            and not str(voice or "").strip()
        ):
            resolved_voice = ""
        else:
            resolved_voice = (
                voice
                or str(default_voices.get(resolved_model) or "")
                or str(service.get("default_voice") or "")
            )
        service_name = (
            tts_handler.OPENAI_COMPAT_SERVICE
            if service.get("is_custom")
            else str(service.get("name") or service_id)
        )
        raw_service_settings = service.get("settings")
        service_settings = raw_service_settings if isinstance(raw_service_settings, dict) else {}
        settings = {
            **BUILTIN_DEFAULTS["tts"],
            **default_value,
            **service_settings,
            **connection_value,
            "service": service_name,
            "model": resolved_model,
            "xtts_model": resolved_model,
            "voice": resolved_voice,
            "speaker": resolved_voice,
            "language": language or str(default_value.get("language") or "en"),
            "preview_service_id": resolved_id,
            "preview_adapter": resolved_adapter,
            "preview_api_base": str(service.get("api_base") or ""),
        }
        if generation_prompt is not None:
            # A supplied direction is authoritative for this preview. Empty
            # explicitly clears both aliases; omission keeps saved directions.
            settings["generation_prompt"] = generation_prompt.strip()
            settings["openai_audio_instructions"] = ""
        if seed is not None:
            settings["seed"] = int(seed)
            if is_audio_cpp:
                settings["audio_cpp_seed"] = int(seed)
                settings["_preview_seed_explicit"] = True
        if service.get("is_custom"):
            settings["openai_audio_endpoint"] = str(service.get("id") or service_id).strip()
        if is_audio_cpp and model_voice_mode == "design":
            # Validate the effective directions, including inherited settings.
            # This compiles a payload only; no provider request is started.
            tts_handler._build_audio_cpp_audio_payload("", settings, service)
        return settings
