"""Global settings reads and revisioned replacement within one writer."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from pandrator.logic.tts_provider_switch import (
    normalize_tts_voice_aliases,
    prepare_tts_provider_switch,
)
from pandrator.runtime import DataPaths
from pandrator.web.accounts.identity import initial_personal_workspace

from ..access.contracts import AccessContext
from ..access.workspace_policy import actor_manages_workspace
from ..accounts.execution_actor import current_execution_actor
from ..credentials.credentials import (
    contains_inline_secret,
    prepare_stt_settings_for_storage,
    prepare_tts_settings_for_storage,
    redact_inline_secrets,
)
from ..db.database import Database
from ..db.maintenance import check_preferences
from ..db.models import (
    AppSetting,
    AppSettingHistory,
    WorkspaceSetting,
    WorkspaceSettingHistory,
    utcnow,
)
from ..ownership.settings_identity import (
    HOST_SETTING_KEYS,
    settings_workspace_id,
    workspace_setting_in_workspace,
)
from .connection_fields import ReachFields, reach_fields, require_stored_reach
from .host_field_trust import host_workspace_trusted
from .network_reach import (
    ALLOWED_ADDRESSES_SETTING,
    prepare_allowed_addresses,
    workspace_reach,
)
from .setting_values import check_setting_values, unlisted_settings
from .settings_access import SERVICE_SETTING_KEYS, SettingsScopeInvalid, require_settings_access
from .settings_policy import (
    BUILTIN_DEFAULTS,
    SETTING_SECTIONS,
    clamp_mix_levels,
    split_legacy_stt_settings,
    validate_audio_pause_settings,
    validate_dialogue_flow_setting,
    validate_mix_levels,
    validate_output_defaults,
    validate_stt_replacement,
    validate_tts_retry_settings,
    validate_voiceover_repair_settings,
    without_chapter_pause_marker,
    without_single_work_details,
    without_stale_switches,
)
from .source_narration_settings import validate_source_narration_settings
from .workspace_settings import migrate_legacy_subtitle_settings


class SettingPreconditionError(Exception):
    def __init__(self, code: str, message: str, status_code: int):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class GlobalSettingsService:
    def __init__(self, database: Database, paths: DataPaths):
        self.database = database
        self.paths = paths

    def defaults(
        self,
        section: str,
        *,
        workspace_id: str | None = None,
        access_context: AccessContext | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        if section not in SETTING_SECTIONS:
            raise KeyError(section)
        with self.database.snapshot_session() as session:
            if access_context is None and session_id is not None:
                raise SettingsScopeInvalid("Session scope requires an access context.")
            authority = (
                require_settings_access(
                    session,
                    access_context,
                    f"defaults.{section}",
                    workspace_id=workspace_id,
                    session_id=session_id,
                )
                if access_context is not None
                else None
            )
            actual_workspace_id = settings_workspace_id(
                session,
                workspace_id=authority.workspace_id if authority is not None else workspace_id,
            )
            record = workspace_setting_in_workspace(
                session, actual_workspace_id, f"defaults.{section}"
            )
            value = (
                dict(record.value_json or {})
                if record and isinstance(record.value_json, dict)
                else {}
            )
            revision = record.revision if record else 0
            if section == "stt":
                value, _ = split_legacy_stt_settings(value, reject_conflicts=False)
            elif section == "output":
                value = without_single_work_details(clamp_mix_levels(value))
            elif section == "subtitles":
                legacy = workspace_setting_in_workspace(
                    session, actual_workspace_id, "defaults.stt"
                )
                _, legacy_subtitles = split_legacy_stt_settings(
                    dict(legacy.value_json or {}) if legacy else {},
                    reject_conflicts=False,
                )
                value = {**legacy_subtitles, **value}
        return redact_inline_secrets(
            {
                "section": section,
                "builtin": BUILTIN_DEFAULTS[section],
                "value": value,
                "effective": {**BUILTIN_DEFAULTS[section], **value},
                "revision": revision,
                **(authority.metadata() if authority is not None else {}),
            }
        )

    def get(
        self,
        setting_key: str,
        *,
        workspace_id: str | None = None,
        access_context: AccessContext | None = None,
    ) -> dict[str, Any]:
        with self.database.snapshot_session() as session:
            authority = (
                require_settings_access(
                    session, access_context, setting_key, workspace_id=workspace_id
                )
                if access_context is not None
                else None
            )
            actual_workspace_id = settings_workspace_id(
                session,
                workspace_id=authority.workspace_id if authority is not None else workspace_id,
            )
            if setting_key in HOST_SETTING_KEYS:
                self._require_host_scope(session, actual_workspace_id)
                record = session.get(AppSetting, setting_key)
            else:
                record = workspace_setting_in_workspace(session, actual_workspace_id, setting_key)
            if record is None:
                raise KeyError(setting_key)
            payload = self._payload(record)
            if setting_key == "defaults.output" and isinstance(payload["value"], dict):
                # Saved before these were refused as defaults: whoever sends back
                # what was read must not be refused for them.
                payload["value"] = without_single_work_details(payload["value"])
            return {
                **payload,
                **(authority.metadata() if authority is not None else {}),
            }

    @staticmethod
    def _require_host_scope(session: Session, workspace_id: str) -> None:
        if workspace_id != initial_personal_workspace(session).id:
            raise ValueError("Host settings are only available in the initial personal workspace.")

    @staticmethod
    def _payload(record: AppSetting | WorkspaceSetting) -> dict[str, Any]:
        return {
            "key": record.key,
            "value": redact_inline_secrets(record.value_json),
            "revision": record.revision,
            "updated_at": record.updated_at.isoformat(),
        }

    def _refuse_new_addresses(
        self, value: Any, workspace_id: str | None, access_context: AccessContext | None
    ) -> None:
        """Refuse a speech service at an address this workspace may not use.

        Asked before the writer is taken, since looking up a name can take
        seconds. An address that is already saved may stay: the call refuses it.
        """

        def addresses(settings: Any) -> dict[str, str]:
            records = settings.get("provider_configs") if isinstance(settings, dict) else None
            return {
                str(item.get("id") or item.get("name") or ""): str(
                    item.get("api_base") or item.get("base_url") or ""
                ).strip()
                for item in (records if isinstance(records, list) else [])
                if isinstance(item, dict)
                and item.get("enabled", True)
                and item.get("connection_mode") != "managed_local"
            }

        with self.database.snapshot_session() as session:
            if access_context is not None:
                workspace_id = require_settings_access(
                    session, access_context, "services.tts", workspace_id=workspace_id, write=True
                ).workspace_id
            actual_workspace_id = settings_workspace_id(session, workspace_id=workspace_id)
            reach = workspace_reach(session, actual_workspace_id)
            record = workspace_setting_in_workspace(session, actual_workspace_id, "services.tts")
            saved = addresses(record.value_json) if record is not None else {}
        if reach is None:
            return
        for service, address in addresses(value).items():
            if address and address != saved.get(service):
                reach.require_url(address)

    def replace(
        self,
        setting_key: str,
        value: Any,
        revision_token: str,
        *,
        workspace_id: str | None = None,
        access_context: AccessContext | None = None,
    ) -> dict[str, Any]:
        """Preserve create tokens and optimistic replacement under the writer."""
        if not setting_key or len(setting_key) > 120:
            raise ValueError("Invalid setting key.")
        if setting_key == "web.preferences":
            check_preferences(value)
        if setting_key == ALLOWED_ADDRESSES_SETTING:
            value = prepare_allowed_addresses(value)
        if setting_key == "services.tts":
            self._refuse_new_addresses(value, workspace_id, access_context)
        with self.database.immediate_session() as session:
            authority = (
                require_settings_access(
                    session, access_context, setting_key, workspace_id=workspace_id, write=True
                )
                if access_context is not None
                else None
            )
            actual_workspace_id = settings_workspace_id(
                session,
                workspace_id=authority.workspace_id if authority is not None else workspace_id,
            )
            is_host_setting = setting_key in HOST_SETTING_KEYS
            if is_host_setting:
                self._require_host_scope(session, actual_workspace_id)
                record = session.get(AppSetting, setting_key)
            else:
                record = workspace_setting_in_workspace(session, actual_workspace_id, setting_key)
            if record is None:
                if revision_token not in {"", "0", "*"}:
                    raise SettingPreconditionError(
                        "revision_conflict",
                        "The setting does not exist at that revision.",
                        409,
                    )
            else:
                try:
                    expected = int(revision_token)
                except ValueError as error:
                    raise SettingPreconditionError(
                        "precondition_required",
                        "If-Match must contain the current setting revision.",
                        428,
                    ) from error
                if expected != record.revision:
                    raise SettingPreconditionError(
                        "revision_conflict",
                        "The setting changed in another client.",
                        409,
                    )
            if not is_host_setting:
                # Defaults and other workspace keys may select connections. Only
                # a credential-scoped actor may add or change a connection field,
                # and only the administrator, in the original workspace, a host
                # executable or file path. Service catalogues already need the
                # credentials scope; their provider records may still not carry
                # a host field from any other workspace.
                found = reach_fields(value, record.value_json if record is not None else {})
                if setting_key in SERVICE_SETTING_KEYS:
                    found = ReachFields(host=found.host)
                require_stored_reach(
                    found,
                    host_workspace_trusted=lambda: host_workspace_trusted(
                        session, actual_workspace_id
                    ),
                    manages_workspace=lambda: actor_manages_workspace(
                        session,
                        access_context.actor
                        if access_context is not None
                        else current_execution_actor.get(),
                        actual_workspace_id,
                    ),
                    where=f"settings.{setting_key}",
                )
            prepared_value = (
                prepare_tts_settings_for_storage(
                    session,
                    self.database,
                    self.paths,
                    value,
                    record.value_json if record is not None else {},
                    workspace_id=actual_workspace_id,
                )
                if setting_key == "services.tts"
                else prepare_stt_settings_for_storage(
                    session,
                    self.database,
                    self.paths,
                    value,
                    record.value_json if record is not None else {},
                    workspace_id=actual_workspace_id,
                )
                if setting_key == "services.stt"
                else value
            )
            if setting_key == "defaults.stt":
                prepared_value, incoming_subtitles = split_legacy_stt_settings(prepared_value)
                previous_stt, previous_subtitles = split_legacy_stt_settings(
                    dict(record.value_json or {}) if record else {},
                    reject_conflicts=False,
                )
                validate_stt_replacement(prepared_value, previous_stt)
                migrate_legacy_subtitle_settings(
                    session,
                    {**previous_subtitles, **incoming_subtitles},
                    workspace_id=actual_workspace_id,
                )
            if setting_key == "defaults.audio":
                validate_audio_pause_settings(prepared_value)
                prepared_value = without_chapter_pause_marker(prepared_value)
            if setting_key == "defaults.output":
                if not isinstance(prepared_value, dict):
                    raise ValueError("The output defaults must be an object.")
                validate_mix_levels(prepared_value)
                validate_output_defaults(prepared_value)
                prepared_value = without_single_work_details(prepared_value)
            if setting_key == "defaults.source_cleaning":
                validate_source_narration_settings(prepared_value)
            if setting_key == "defaults.text":
                validate_dialogue_flow_setting(prepared_value)
            if setting_key == "defaults.tts":
                validate_tts_retry_settings(prepared_value)
                validate_voiceover_repair_settings(prepared_value)
                previous = {
                    **BUILTIN_DEFAULTS["tts"],
                    **(record.value_json if record is not None else {}),
                }
                prepared_value = without_stale_switches(
                    normalize_tts_voice_aliases(
                        prepare_tts_provider_switch(previous, prepared_value)
                    ),
                    record.value_json if record is not None else {},
                )
            if setting_key == "defaults.source_passages":
                from pandrator.logic.dubbing.source_passage_settings import (
                    SOURCE_PASSAGE_DEFAULTS,
                    normalize_source_passage_settings,
                )

                if not isinstance(prepared_value, dict):
                    raise ValueError("source_passages defaults must be an object.")
                unknown = set(prepared_value) - set(SOURCE_PASSAGE_DEFAULTS)
                if unknown:
                    raise ValueError(f"Unknown source_passages keys: {sorted(unknown)}")
                # PUT replaces sparse defaults; {} restores built-in values.
                try:
                    normalize_source_passage_settings(prepared_value)
                except TypeError as error:
                    raise ValueError(str(error)) from error
            if setting_key.startswith("defaults."):
                check_setting_values(
                    setting_key.removeprefix("defaults."),
                    prepared_value,
                    record.value_json if record is not None else None,
                )
            if setting_key not in {"services.tts", "services.stt"} and contains_inline_secret(
                prepared_value
            ):
                raise ValueError(
                    "API keys and other credentials must be saved in provider settings."
                )
            if record is None:
                record = (
                    AppSetting(key=setting_key, value_json=prepared_value, revision=1)
                    if is_host_setting
                    else WorkspaceSetting(
                        workspace_id=actual_workspace_id,
                        key=setting_key,
                        value_json=prepared_value,
                        revision=1,
                    )
                )
                session.add(record)
            else:
                history = (
                    AppSettingHistory(
                        key=record.key,
                        value_json=record.value_json,
                        revision=record.revision,
                    )
                    if is_host_setting
                    else WorkspaceSettingHistory(
                        workspace_id=actual_workspace_id,
                        key=record.key,
                        value_json=record.value_json,
                        revision=record.revision,
                    )
                )
                session.add(history)
                record.value_json = prepared_value
                record.revision += 1
                record.updated_at = utcnow()
            session.flush()
            result = {
                **self._payload(record),
                **(authority.metadata() if authority is not None else {}),
            }
        if setting_key.startswith("defaults.") and (
            unlisted := unlisted_settings(setting_key.removeprefix("defaults."), value)
        ):
            result["unlisted"] = unlisted
        return result
