"""Provider, model and credential administration HTTP routes."""

from __future__ import annotations

import json
from functools import wraps
from typing import Any
from urllib.parse import urlsplit

from flask import jsonify, request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from pandrator.runtime import DataPaths

from ..access.contracts import AccessDenied, ProjectNotFound, WorkspaceNotFound
from ..access.session_policy import SessionNotFound
from ..access.workspace_policy import WorkspaceAccess, WorkspaceAction
from ..accounts.actor_authorization import ActorAuthorizationDenied
from ..credentials.credentials import (
    _HOST_CREDENTIAL_REQUIRED,
    AUXILIARY_CREDENTIALS,
    auxiliary_credential_key,
    auxiliary_profiles,
    auxiliary_reference_map,
    configure_credential_reference,
    credential_backend,
    credential_backend_profiles,
    credential_reference_input,
    database_reference,
    delete_managed_reference,
    is_own_endpoint,
    llm_provider_credential_key,
    provider_credential_key,
    provider_credential_status,
    provider_environment_variable,
    redact_inline_secrets,
    reference_key,
    resolve_provider_credential,
    set_auxiliary_reference,
    validate_provider_options,
    validate_request_options,
    validate_vertex_service_account_json,
)
from ..db.database import Database
from ..db.models import Provider, ProviderModel, utcnow
from ..http.domain_blueprints import DomainBlueprints
from ..http.http_serialization import model_payload as _model_dict
from ..http.route_context import RouteContext
from ..http.schemas import (
    CredentialUpdate,
    ModelCreate,
    ModelUpdate,
    ProviderCreate,
    ProviderTestRequest,
    ProviderUpdate,
)
from ..ownership.provider_identity import (
    model_in_namespace,
    provider_in_namespace,
    provider_namespace,
)
from ..settings.network_reach import workspace_reach
from .provider_access import (
    ProviderScopeInvalid,
    member_model_catalogue,
    member_provider_catalogue,
    require_provider_workspace,
)

_KEY_OF_THE_SERVICE = (
    "The key saved for the service is not sent to another server. Enter the key of this server."
)


def _address_key(address: object) -> tuple[str, str, int | None] | None:
    configured = str(address or "").strip()
    if not configured:
        return None
    try:
        parsed = urlsplit(configured if "://" in configured else f"//{configured}")
        host = (parsed.hostname or "").lower()
        if not host:
            return None
        scheme = (parsed.scheme or "http").lower()
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80 if scheme == "http" else None
    return scheme, host, port


def _address_label(key: tuple[str, str, int | None]) -> str:
    scheme, host, port = key
    host_text = f"[{host}]" if ":" in host else host
    return f"{scheme}://{host_text}" + (f":{port}" if port is not None else "")


def _credential_place(
    provider_key: object,
    options: dict[str, Any] | None,
    base_url: object,
) -> tuple[bool, str]:
    """Whether an own server is meant, and the readable place it leads to."""
    key = str(provider_key or "").strip().lower()
    if not is_own_endpoint(key, options, base_url):
        return False, key
    address = str(base_url or "").strip()
    parsed = _address_key(address)
    return True, _address_label(parsed) if parsed is not None else address


def _service_address(provider_key: object, base_url: object) -> tuple[str, str, int | None] | None:
    address = _address_key(base_url)
    if address is not None:
        return address
    from .provider_settings import LLM_PROVIDER_PROFILES

    key = str(provider_key or "").strip().lower().replace("-", "_")
    for profile in LLM_PROVIDER_PROFILES:
        if str(profile.get("provider_key") or "").strip().lower().replace("-", "_") != key:
            continue
        if (profile.get("options") or {}).get("is_custom"):
            continue
        configured = _address_key(profile.get("base_url"))
        if configured is not None:
            return configured
    return None


def _saved_key_belongs_to_connection(
    reference: object,
    provider_id: object,
    options: dict[str, Any] | None,
) -> bool:
    """Whether a saved reference belongs to this connection, not to its service."""
    backend = credential_backend(reference)
    if backend == "database":
        return reference_key(reference) == provider_credential_key(provider_id)
    if backend == "environment":
        # Nobody but the person who set up an own server names a variable for it.
        return (
            bool((options or {}).get("is_custom"))
            or credential_reference_input(reference)
            == str((options or {}).get("api_key_env") or "").strip()
        )
    return True


def _same_credential_place(
    old_key: object,
    old_options: dict[str, Any] | None,
    old_base_url: object,
    new_key: object,
    new_options: dict[str, Any] | None,
    new_base_url: object,
    *,
    saved_key_is_own_connection: bool = False,
) -> tuple[bool, str, str]:
    """Whether a blank field may keep the saved key at the place it now leads to.

    An own server keeps the key that belongs to its own connection when its
    address changes. Otherwise the key stays only when the connection leads
    to the same service or address before and after.
    """

    old_own, old_place = _credential_place(old_key, old_options, old_base_url)
    new_own, new_place = _credential_place(new_key, new_options, new_base_url)
    if old_own and new_own:
        same = old_place == new_place or saved_key_is_own_connection
        return same, old_place, new_place
    if not old_own and not new_own:
        return old_place == new_place, old_place, new_place
    if old_own:
        same = _address_key(old_base_url) is not None and _address_key(
            old_base_url
        ) == _service_address(new_key, new_base_url)
    else:
        same = _service_address(old_key, old_base_url) is not None and _service_address(
            old_key, old_base_url
        ) == _address_key(new_base_url)
    return same, old_place, new_place


def _saved_key_moved_message(old_place: str, new_place: str) -> str:
    return (
        f"The saved key belongs to {old_place or 'the previous server'}. "
        f"Enter the key for {new_place or 'this connection'}."
    )


def _provider_model_payload(record: ProviderModel) -> dict[str, Any]:
    payload = _model_dict(
        record,
        (
            "id",
            "provider_id",
            "model_id",
            "is_active",
            "is_default",
            "default_temperature",
            "default_reasoning_effort",
            "input_cost_per_million",
            "cached_input_cost_per_million",
            "output_cost_per_million",
            "context_window_tokens",
            "max_output_tokens",
            "options_json",
            "revision",
        ),
    )
    input_modalities = list(record.input_modalities_json or ["text"])
    output_modalities = list(record.output_modalities_json or ["text"])
    payload["input_modalities"] = input_modalities
    payload["output_modalities"] = output_modalities
    payload["supports_audio_input"] = "audio" in input_modalities
    return payload


def _provider_payload(provider: Provider, database: Database, paths: DataPaths) -> dict[str, Any]:
    if not provider.workspace_id:
        raise ValueError("The provider has no stored workspace ownership.")
    payload = _model_dict(
        provider,
        (
            "id",
            "kind",
            "provider_key",
            "label",
            "enabled",
            "base_url",
            "secret_ref",
            "options_json",
            "revision",
        ),
    )
    fallback_env = provider_environment_variable(
        provider.provider_key, provider.options_json, provider.base_url
    )
    share_credential = not is_own_endpoint(
        provider.provider_key, provider.options_json, provider.base_url
    )
    payload.update(
        provider_credential_status(
            database,
            paths,
            provider.provider_key,
            provider.secret_ref,
            fallback_environment_variable=fallback_env,
            shared=share_credential,
            workspace_id=provider.workspace_id,
        )
    )
    payload["credential_backend"] = credential_backend(provider.secret_ref)
    payload["credential_reference"] = credential_reference_input(provider.secret_ref)
    payload["options_json"] = redact_inline_secrets(payload.get("options_json") or {})
    return payload


def register_provider_routes(app: DomainBlueprints, context: RouteContext) -> None:
    database = context.services.database
    paths = context.services.paths
    error_response = context.guards.error_response
    require_scope = context.guards.require_scope

    def management_allowed(access: WorkspaceAccess) -> bool:
        return (
            WorkspaceAction.MANAGE in access.allowed_actions
            and "app.credentials.write" in context.guards.access_context().actor.scopes
        )

    def scope(
        db_session, *, action=WorkspaceAction.READ, catalogue=False, run=False, workspace_id=None
    ):
        access = require_provider_workspace(
            db_session,
            context.guards.access_context(),
            request.args.get("workspace_id") if workspace_id is None else workspace_id,
            action=action,
            session_id=request.args.get("session_id") if catalogue else None,
            run=run,
        )
        return provider_namespace(db_session, workspace_id=access.id), access

    def scoped_errors(function):
        @wraps(function)
        def wrapped(*args, **kwargs):
            try:
                return function(*args, **kwargs)
            except (WorkspaceNotFound, SessionNotFound, ProjectNotFound):
                return error_response("not_found", "Provider workspace not found.", 404)
            except ProviderScopeInvalid as error:
                return error_response("validation_error", str(error), 422)

        return wrapped

    def refused_address(base_url, provider_id=None):
        """The answer to an address this workspace may not use, asked before the write.

        Looking up a name can take seconds, which no writer should wait for. An
        address saved earlier may stay; the call itself refuses it.
        """
        with database.snapshot_session() as db_session:
            namespace, _access = scope(db_session, action=WorkspaceAction.MANAGE)
            reach = workspace_reach(db_session, namespace.workspace_id)
            saved = (
                provider_in_namespace(db_session, provider_id, namespace) if provider_id else None
            )
            unchanged = saved is not None and saved.base_url == base_url
        if unchanged or not str(base_url or "").strip():
            return None
        if _address_key(base_url) is None:
            return error_response(
                "validation_error",
                "This address cannot be read. Write it like http://localhost:8000/v1.",
                422,
            )
        if reach is None:
            return None
        try:
            reach.require_url(str(base_url).strip())
        except ValueError as error:
            return error_response("address_not_allowed", str(error), 422)
        return None

    @app.get("/api/v1/providers")
    @require_scope("app.read")
    @scoped_errors
    def provider_list():
        with database.snapshot_session() as db_session:
            namespace, access = scope(db_session, catalogue=True)
            if WorkspaceAction.MANAGE_READ in access.allowed_actions:
                providers = list(
                    db_session.scalars(
                        select(Provider)
                        .where(Provider.workspace_id == namespace.workspace_id)
                        .order_by(Provider.label)
                    )
                )
                items = [_provider_payload(item, database, paths) for item in providers]
            else:
                items = member_provider_catalogue(db_session, namespace.workspace_id)
            return jsonify(
                {
                    "items": items,
                    "workspace_id": namespace.workspace_id,
                    "can_manage": management_allowed(access),
                    "credential_backends": ["database", "environment", "keyring", "file"]
                    if namespace.host_credentials_allowed
                    else ["database"],
                }
            )

    @app.get("/api/v1/credential-backends")
    @require_scope("app.read")
    def credential_backends():
        return jsonify({"items": credential_backend_profiles()})

    @app.get("/api/v1/providers/profiles")
    @require_scope("app.read")
    def provider_profiles():
        from .provider_settings import list_llm_provider_profiles

        return jsonify({"items": list_llm_provider_profiles()})

    @app.post("/api/v1/providers")
    @require_scope("app.credentials.write")
    @scoped_errors
    def provider_create():
        payload = ProviderCreate.model_validate(request.get_json(silent=True) or {})
        try:
            validate_provider_options(payload.options)
            if (
                payload.provider_key.strip().lower() == "vertex_ai"
                and str(payload.api_key or "").strip()
            ):
                validate_vertex_service_account_json(payload.api_key)
            if payload.credential_backend is not None and payload.secret_ref:
                raise ValueError(
                    "Use the structured credential storage fields or a legacy secret_ref, not both."
                )
            if payload.secret_ref and credential_backend(payload.secret_ref) == "unavailable":
                raise ValueError("The legacy secret_ref uses an unsupported credential scheme.")
        except ValueError as error:
            return error_response("validation_error", str(error), 422)
        refusal = refused_address(payload.base_url)
        if refusal is not None:
            return refusal
        try:
            with database.immediate_session() as db_session:
                namespace, _access = scope(db_session, action=WorkspaceAction.MANAGE)
                if (
                    payload.secret_ref
                    and not namespace.host_credentials_allowed
                    and credential_backend(payload.secret_ref) in {"environment", "keyring", "file"}
                ):
                    raise ValueError(_HOST_CREDENTIAL_REQUIRED)
                if reference_key(payload.secret_ref).startswith("shared:") and is_own_endpoint(
                    payload.provider_key, payload.options, payload.base_url
                ):
                    raise ValueError(_KEY_OF_THE_SERVICE)
                validate_request_options(
                    payload.options, host_credentials=namespace.host_credentials_allowed
                )
                provider = Provider(
                    workspace_id=namespace.workspace_id,
                    kind=payload.kind,
                    provider_key=payload.provider_key,
                    label=payload.label,
                    enabled=payload.enabled,
                    base_url=payload.base_url,
                    secret_ref=payload.secret_ref,
                    options_json=payload.options,
                )
                db_session.add(provider)
                db_session.flush()
                if payload.credential_backend is not None or str(payload.api_key or "").strip():
                    key = llm_provider_credential_key(
                        provider.provider_key,
                        provider.id,
                        provider.options_json,
                        provider.base_url,
                    )
                    credential_kind = (
                        "credentials"
                        if provider.provider_key.strip().lower() == "vertex_ai"
                        else "API key"
                    )
                    configured = configure_credential_reference(
                        db_session,
                        database,
                        paths,
                        key=key,
                        label=f"{provider.label} {credential_kind}",
                        current_reference="",
                        backend=payload.credential_backend or "database",
                        locator=payload.credential_reference or "",
                        secret_value=payload.api_key or "",
                        workspace_id=namespace.workspace_id,
                    )
                    provider.secret_ref = configured.reference
                db_session.flush()
        except (ProviderScopeInvalid, AccessDenied, ActorAuthorizationDenied):
            raise
        except IntegrityError:
            label = str(payload.label or "").strip()
            return error_response(
                "already_exists",
                f"A connection named '{label}' already exists in this workspace.",
                409,
            )
        except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as error:
            return error_response("credential_unavailable", str(error), 422)
        result = _provider_payload(provider, database, paths)
        return jsonify(result), 201

    @app.patch("/api/v1/providers/<provider_id>")
    @require_scope("app.credentials.write")
    @scoped_errors
    def provider_update(provider_id: str):
        raw_etag = request.headers.get("If-Match", "").strip('W/" ')
        try:
            expected_revision = int(raw_etag)
        except ValueError:
            return error_response(
                "precondition_required",
                "If-Match must contain the current provider revision.",
                428,
            )
        payload = ProviderUpdate.model_validate(request.get_json(silent=True) or {})
        conflict_label = str(payload.label or "").strip()
        refusal = refused_address(payload.base_url, provider_id)
        if refusal is not None:
            return refusal
        try:
            with database.immediate_session() as db_session:
                namespace, _access = scope(db_session, action=WorkspaceAction.MANAGE)
                provider = provider_in_namespace(db_session, provider_id, namespace)
                if provider is None:
                    return error_response("not_found", "Provider not found.", 404)
                if provider.revision != expected_revision:
                    return error_response(
                        "revision_conflict", "The provider changed in another client.", 409
                    )
                previous_secret_ref = str(provider.secret_ref or "")
                changes = payload.model_dump(exclude_unset=True)
                submitted_key = str(changes.pop("api_key", "") or "").strip()
                clear_key = bool(changes.pop("clear_api_key", False))
                requested_backend = changes.pop("credential_backend", None)
                requested_locator = changes.pop("credential_reference", "")
                delete_previous = bool(changes.pop("delete_previous_credential", False))
                if submitted_key and clear_key:
                    return error_response(
                        "validation_error",
                        "Choose either a replacement API key or remove the current key.",
                        422,
                    )
                if requested_backend is not None and "secret_ref" in changes:
                    return error_response(
                        "validation_error",
                        "Use the structured credential storage fields or a legacy secret_ref, not both.",
                        422,
                    )
                effective_provider_key = (
                    str(changes.get("provider_key") or provider.provider_key or "").strip().lower()
                )
                if submitted_key and effective_provider_key == "vertex_ai":
                    try:
                        validate_vertex_service_account_json(submitted_key)
                    except ValueError as error:
                        return error_response("validation_error", str(error), 422)
                if "options" in changes:
                    try:
                        validate_provider_options(changes["options"])
                        validate_request_options(
                            changes["options"], host_credentials=namespace.host_credentials_allowed
                        )
                    except ValueError as error:
                        return error_response("validation_error", str(error), 422)
                    changes["options_json"] = changes.pop("options")
                if (
                    "secret_ref" in changes
                    and changes["secret_ref"]
                    and credential_backend(changes["secret_ref"]) == "unavailable"
                ):
                    return error_response(
                        "validation_error",
                        "The legacy secret_ref uses an unsupported credential scheme.",
                        422,
                    )
                if (
                    changes.get("secret_ref")
                    and not namespace.host_credentials_allowed
                    and credential_backend(changes["secret_ref"])
                    in {"environment", "keyring", "file"}
                ):
                    return error_response("credential_unavailable", _HOST_CREDENTIAL_REQUIRED, 422)
                previous_retained = False
                configured_reference = None
                configured_reference_changed = False
                credential_message = ""
                effective_options = changes.get("options_json", provider.options_json)
                effective_base_url = changes.get("base_url", provider.base_url)
                own_endpoint = is_own_endpoint(
                    effective_provider_key, effective_options, effective_base_url
                )
                same_place, old_place, new_place = _same_credential_place(
                    provider.provider_key,
                    provider.options_json,
                    provider.base_url,
                    effective_provider_key,
                    effective_options,
                    effective_base_url,
                    saved_key_is_own_connection=_saved_key_belongs_to_connection(
                        previous_secret_ref, provider.id, provider.options_json
                    ),
                )
                explicit_new_reference = (
                    "secret_ref" in changes
                    and str(changes.get("secret_ref") or "").strip() != previous_secret_ref
                )
                credential_selection_changed = requested_backend is not None and (
                    str(requested_backend).strip().lower()
                    != credential_backend(previous_secret_ref)
                    or str(requested_locator or "").strip()
                    != credential_reference_input(previous_secret_ref)
                )
                if (
                    own_endpoint
                    and changes.get("secret_ref", previous_secret_ref) != previous_secret_ref
                    and reference_key(changes["secret_ref"]).startswith("shared:")
                ):
                    return error_response("credential_unavailable", _KEY_OF_THE_SERVICE, 422)
                if requested_backend is not None or submitted_key:
                    if (
                        not submitted_key
                        and not clear_key
                        and not explicit_new_reference
                        and not credential_selection_changed
                    ):
                        if not same_place and previous_secret_ref:
                            configured_reference_changed = True
                            previous_retained = True
                            credential_message = _saved_key_moved_message(old_place, new_place)
                    else:
                        key = llm_provider_credential_key(
                            effective_provider_key,
                            provider.id,
                            effective_options,
                            effective_base_url,
                        )
                        credential_kind = (
                            "credentials" if effective_provider_key == "vertex_ai" else "API key"
                        )
                        try:
                            configured = configure_credential_reference(
                                db_session,
                                database,
                                paths,
                                key=key,
                                label=f"{changes.get('label') or provider.label} {credential_kind}",
                                current_reference=previous_secret_ref,
                                backend=requested_backend or "database",
                                locator=requested_locator or "",
                                secret_value=submitted_key,
                                delete_previous=delete_previous,
                                workspace_id=namespace.workspace_id,
                            )
                        except (
                            OSError,
                            RuntimeError,
                            ValueError,
                            json.JSONDecodeError,
                        ) as error:
                            db_session.rollback()
                            return error_response("credential_unavailable", str(error), 422)
                        configured_reference = configured.reference
                        configured_reference_changed = True
                        previous_retained = configured.previous_credential_retained
                elif clear_key:
                    current_reference = previous_secret_ref
                    if current_reference:
                        try:
                            delete_managed_reference(
                                db_session,
                                current_reference,
                                preserve_shared=False,
                                workspace_id=namespace.workspace_id,
                            )
                        except RuntimeError as error:
                            db_session.rollback()
                            return error_response("credential_unavailable", str(error), 422)
                    configured_reference_changed = True
                elif not same_place and not explicit_new_reference and previous_secret_ref:
                    # The connection now leads to another place, and the saved
                    # key must not follow it there, wherever it is kept.
                    configured_reference_changed = True
                    previous_retained = True
                    credential_message = _saved_key_moved_message(old_place, new_place)
                if not same_place and "options_json" not in changes:
                    changes["options_json"] = {
                        name: value
                        for name, value in (effective_options or {}).items()
                        if name != "api_key_env"
                    }
                for key, value in changes.items():
                    setattr(provider, key, value)
                if configured_reference_changed:
                    provider.secret_ref = configured_reference
                conflict_label = str(provider.label or "")
                provider.revision += 1
                provider.updated_at = utcnow()
                db_session.flush()
        except IntegrityError:
            return error_response(
                "already_exists",
                f"A connection named '{conflict_label}' already exists in this workspace.",
                409,
            )
        result = _provider_payload(provider, database, paths)
        result["previous_credential_retained"] = previous_retained
        if credential_message:
            result["credential_message"] = credential_message
        response = jsonify(result)
        response.headers["ETag"] = f'"{result["revision"]}"'
        return response

    @app.delete("/api/v1/providers/<provider_id>")
    @require_scope("app.credentials.write")
    @scoped_errors
    def provider_delete(provider_id: str):
        replacement_id = str(
            (request.get_json(silent=True) or {}).get("replacement_model_record_id") or ""
        )
        with database.immediate_session() as db_session:
            namespace, _access = scope(db_session, action=WorkspaceAction.MANAGE)
            provider = provider_in_namespace(db_session, provider_id, namespace)
            if provider is None:
                return error_response("not_found", "Provider not found.", 404)
            active = db_session.scalar(
                select(ProviderModel).where(
                    ProviderModel.provider_id == provider_id,
                    ProviderModel.is_default.is_(True),
                )
            )
            if active is not None:
                replacement = (
                    model_in_namespace(db_session, replacement_id, namespace)
                    if replacement_id
                    else None
                )
                if replacement_id and (
                    replacement is None or replacement.provider_id == provider_id
                ):
                    return error_response(
                        "replacement_required",
                        "Select a default model from another provider before removing this provider.",
                        409,
                    )
                other_active = db_session.scalar(
                    select(ProviderModel.id)
                    .join(Provider, ProviderModel.provider_id == Provider.id)
                    .where(
                        Provider.workspace_id == namespace.workspace_id,
                        ProviderModel.is_active.is_(True),
                        Provider.id != provider_id,
                    )
                    .limit(1)
                )
                if replacement is None and other_active is not None:
                    return error_response(
                        "replacement_required",
                        "Select a default model from another provider before removing this provider.",
                        409,
                    )
                if replacement is not None:
                    replacement.is_active = True
                    replacement.is_default = True
            try:
                delete_managed_reference(
                    db_session,
                    str(
                        provider.secret_ref
                        or database_reference(provider_credential_key(provider.id))
                    ),
                    workspace_id=namespace.workspace_id,
                )
            except RuntimeError as error:
                db_session.rollback()
                return error_response("credential_unavailable", str(error), 422)
            db_session.delete(provider)
        return "", 204

    @app.post("/api/v1/providers/<provider_id>/models")
    @require_scope("app.credentials.write")
    @scoped_errors
    def model_create(provider_id: str):
        payload = ModelCreate.model_validate(request.get_json(silent=True) or {})
        try:
            validate_provider_options(payload.options)
        except ValueError as error:
            return error_response("validation_error", str(error), 422)
        try:
            with database.immediate_session() as db_session:
                namespace, _access = scope(db_session, action=WorkspaceAction.MANAGE)
                if provider_in_namespace(db_session, provider_id, namespace) is None:
                    return error_response("not_found", "Provider not found.", 404)
                if payload.is_default:
                    for existing in db_session.scalars(
                        select(ProviderModel)
                        .join(Provider, Provider.id == ProviderModel.provider_id)
                        .where(Provider.workspace_id == namespace.workspace_id)
                    ):
                        existing.is_default = False
                model = ProviderModel(
                    provider_id=provider_id,
                    model_id=payload.model_id,
                    is_active=payload.is_active or payload.is_default,
                    is_default=payload.is_default,
                    default_temperature=payload.default_temperature,
                    default_reasoning_effort=payload.default_reasoning_effort,
                    input_cost_per_million=payload.input_cost_per_million,
                    cached_input_cost_per_million=payload.cached_input_cost_per_million,
                    output_cost_per_million=payload.output_cost_per_million,
                    context_window_tokens=payload.context_window_tokens,
                    max_output_tokens=payload.max_output_tokens,
                    input_modalities_json=payload.input_modalities,
                    output_modalities_json=payload.output_modalities,
                    options_json=payload.options,
                )
                db_session.add(model)
                db_session.flush()
                result = _provider_model_payload(model)
        except IntegrityError:
            return error_response(
                "already_exists",
                f"A model with the ID '{payload.model_id}' already exists on this connection.",
                409,
            )
        return jsonify(result), 201

    @app.post("/api/v1/providers/<provider_id>/test")
    @require_scope("app.credentials.write")
    @scoped_errors
    def provider_test(provider_id: str):
        from pandrator.logic.llm_handler import chat_completion_with_metadata

        from .provider_settings import build_llm_settings

        payload = ProviderTestRequest.model_validate(request.get_json(silent=True) or {})
        with database.snapshot_session() as db_session:
            namespace, _access = scope(db_session, action=WorkspaceAction.MANAGE, run=True)
            provider = provider_in_namespace(db_session, provider_id, namespace)
            if provider is None:
                return error_response("not_found", "Provider not found.", 404)
            expected_revision = provider.revision
            selected = payload.model_id or db_session.scalar(
                select(ProviderModel.model_id).where(
                    ProviderModel.provider_id == provider_id,
                    ProviderModel.is_active.is_(True),
                    ProviderModel.is_default.is_(True),
                )
            )
            if not selected:
                selected = db_session.scalar(
                    select(ProviderModel.model_id)
                    .where(
                        ProviderModel.provider_id == provider_id,
                        ProviderModel.is_active.is_(True),
                    )
                    .order_by(ProviderModel.model_id)
                )
            if not selected:
                return error_response(
                    "validation_error",
                    "Activate at least one model before testing this provider.",
                    422,
                )
        try:
            settings, model_name = build_llm_settings(
                database,
                paths,
                requested_model=selected,
                requested_provider_id=provider_id,
                request_timeout_seconds=30,
                workspace_id=namespace.workspace_id,
            )
        except (OSError, RuntimeError, ValueError) as error:
            return error_response("credential_unavailable", str(error), 422)
        settings.llm_max_attempts = 1
        with database.snapshot_session() as db_session:
            current_namespace, _current_access = scope(
                db_session,
                action=WorkspaceAction.MANAGE,
                run=True,
                workspace_id=namespace.workspace_id,
            )
            current = provider_in_namespace(db_session, provider_id, current_namespace)
            if current is None:
                return error_response("not_found", "Provider not found.", 404)
            if current.revision != expected_revision:
                return error_response(
                    "revision_conflict", "The provider changed in another client.", 409
                )
        from pandrator.logic.llm_handler import LLMRequestError

        try:
            result = chat_completion_with_metadata(
                messages=[{"role": "user", "content": "Reply with exactly OK."}],
                model_name=model_name,
                llm_settings=settings,
            )
        except LLMRequestError as error:
            return error_response("provider_test_failed", str(error), 422)
        with database.snapshot_session() as db_session:
            current_namespace, _current_access = scope(
                db_session,
                action=WorkspaceAction.MANAGE,
                run=True,
                workspace_id=namespace.workspace_id,
            )
            current = provider_in_namespace(db_session, provider_id, current_namespace)
            if current is None:
                return error_response("not_found", "Provider not found.", 404)
            if current.revision != expected_revision:
                return error_response(
                    "revision_conflict", "The provider changed in another client.", 409
                )
        if not result.content:
            return error_response(
                "provider_test_failed",
                "The provider returned no usable response. Check its URL, secret reference, and model ID.",
                422,
            )
        return jsonify(
            {
                "ok": True,
                "model": result.model or model_name,
                "response": result.content[:80],
                "cost": result.cost,
                "cost_source": result.cost_source,
            }
        )

    @app.get("/api/v1/providers/<provider_id>/models")
    @require_scope("app.read")
    @scoped_errors
    def model_list(provider_id: str):
        with database.snapshot_session() as db_session:
            namespace, access = scope(db_session, catalogue=True)
            config = WorkspaceAction.MANAGE_READ in access.allowed_actions
            statement = select(Provider.id).where(
                Provider.id == provider_id, Provider.workspace_id == namespace.workspace_id
            )
            if not config:
                statement = statement.where(Provider.enabled.is_(True))
            if db_session.scalar(statement) is None:
                return error_response("not_found", "Provider not found.", 404)
            if config:
                records = list(
                    db_session.scalars(
                        select(ProviderModel)
                        .where(ProviderModel.provider_id == provider_id)
                        .order_by(ProviderModel.model_id)
                    )
                )
                items = [_provider_model_payload(item) for item in records]
            else:
                items = member_model_catalogue(db_session, provider_id, namespace.workspace_id)
            return jsonify(
                {
                    "items": items,
                    "workspace_id": namespace.workspace_id,
                    "can_manage": management_allowed(access),
                }
            )

    @app.patch("/api/v1/providers/<provider_id>/models/<model_record_id>")
    @require_scope("app.credentials.write")
    @scoped_errors
    def model_update(provider_id: str, model_record_id: str):
        raw_etag = request.headers.get("If-Match", "").strip('W/" ')
        try:
            expected_revision = int(raw_etag)
        except ValueError:
            return error_response(
                "precondition_required",
                "If-Match must contain the current model revision.",
                428,
            )
        payload = ModelUpdate.model_validate(request.get_json(silent=True) or {})
        conflict_model_id = str(payload.model_id or "").strip()
        try:
            with database.immediate_session() as db_session:
                namespace, _access = scope(db_session, action=WorkspaceAction.MANAGE)
                model = model_in_namespace(
                    db_session, model_record_id, namespace, provider_id=provider_id
                )
                if model is None or model.provider_id != provider_id:
                    return error_response("not_found", "Model not found.", 404)
                if model.revision != expected_revision:
                    return error_response(
                        "revision_conflict",
                        "The model settings changed in another client.",
                        409,
                    )
                changes = payload.model_dump(exclude_unset=True)
                if changes.get("is_active") is False and model.is_default:
                    return error_response(
                        "validation_error",
                        "Choose another application default before deactivating this model.",
                        422,
                    )
                if "options" in changes:
                    try:
                        validate_provider_options(changes["options"])
                    except ValueError as error:
                        return error_response("validation_error", str(error), 422)
                if changes.pop("is_default", False):
                    for existing in db_session.scalars(
                        select(ProviderModel)
                        .join(Provider, Provider.id == ProviderModel.provider_id)
                        .where(Provider.workspace_id == namespace.workspace_id)
                    ):
                        existing.is_default = existing.id == model.id
                    changes["is_active"] = True
                if "input_modalities" in changes:
                    changes["input_modalities_json"] = changes.pop("input_modalities")
                if "output_modalities" in changes:
                    changes["output_modalities_json"] = changes.pop("output_modalities")
                if "options" in changes:
                    changes["options_json"] = changes.pop("options")
                for key, value in changes.items():
                    setattr(model, key, value)
                conflict_model_id = str(model.model_id or "")
                model.revision += 1
                db_session.flush()
                result = _provider_model_payload(model)
        except IntegrityError:
            return error_response(
                "already_exists",
                f"A model with the ID '{conflict_model_id}' already exists on this connection.",
                409,
            )
        response = jsonify(result)
        response.headers["ETag"] = f'"{result["revision"]}"'
        return response

    @app.delete("/api/v1/providers/<provider_id>/models/<model_record_id>")
    @require_scope("app.credentials.write")
    @scoped_errors
    def model_delete(provider_id: str, model_record_id: str):
        body = request.get_json(silent=True) or {}
        replacement_record_id = str(body.get("replacement_model_record_id") or "")
        replacement_model_id = str(body.get("replacement_model_id") or "")
        with database.immediate_session() as db_session:
            namespace, _access = scope(db_session, action=WorkspaceAction.MANAGE)
            model = model_in_namespace(
                db_session, model_record_id, namespace, provider_id=provider_id
            )
            if model is None or model.provider_id != provider_id:
                return error_response("not_found", "Model not found.", 404)
            if model.is_default:
                replacement = (
                    model_in_namespace(db_session, replacement_record_id, namespace)
                    if replacement_record_id
                    else None
                )
                if replacement is None and replacement_model_id:
                    replacement = db_session.scalar(
                        select(ProviderModel).where(
                            ProviderModel.provider_id == provider_id,
                            ProviderModel.model_id == replacement_model_id,
                        )
                    )
                requested_replacement = bool(replacement_record_id or replacement_model_id)
                if requested_replacement and (replacement is None or replacement.id == model.id):
                    return error_response(
                        "replacement_required",
                        "Select a replacement before deleting the active default model.",
                        409,
                    )
                other_active = db_session.scalar(
                    select(ProviderModel.id)
                    .join(Provider, ProviderModel.provider_id == Provider.id)
                    .where(
                        Provider.workspace_id == namespace.workspace_id,
                        ProviderModel.is_active.is_(True),
                        ProviderModel.id != model.id,
                    )
                    .limit(1)
                )
                if replacement is None and other_active is not None:
                    return error_response(
                        "replacement_required",
                        "Select a replacement before deleting the active default model.",
                        409,
                    )
                if replacement is not None:
                    replacement.is_active = True
                    replacement.is_default = True
            db_session.delete(model)
        return "", 204

    @app.post("/api/v1/providers/<provider_id>/models/refresh")
    @require_scope("app.credentials.write")
    @scoped_errors
    def model_refresh(provider_id: str):
        from pandrator.logic.llm_handler import discover_provider_models

        with database.snapshot_session() as db_session:
            namespace, _access = scope(db_session, action=WorkspaceAction.MANAGE, run=True)
            provider = provider_in_namespace(db_session, provider_id, namespace)
            if provider is None:
                return error_response("not_found", "Provider not found.", 404)
            expected_revision = provider.revision
            existing_ids = list(
                db_session.scalars(
                    select(ProviderModel.model_id).where(ProviderModel.provider_id == provider_id)
                ).all()
            )
            fallback_env = provider_environment_variable(
                provider.provider_key, provider.options_json, provider.base_url
            )
            share_credential = not is_own_endpoint(
                provider.provider_key, provider.options_json, provider.base_url
            )
        try:
            credential = resolve_provider_credential(
                database,
                paths,
                provider.provider_key,
                provider.secret_ref,
                fallback_environment_variable=fallback_env,
                shared=share_credential,
                workspace_id=namespace.workspace_id,
            )
        except (OSError, RuntimeError, ValueError) as error:
            return error_response(
                "credential_unavailable",
                f"The credential for provider '{provider.label}' could not be read: {error}",
                422,
            )
        with database.snapshot_session() as db_session:
            current_namespace, _current_access = scope(
                db_session,
                action=WorkspaceAction.MANAGE,
                run=True,
                workspace_id=namespace.workspace_id,
            )
            current = provider_in_namespace(db_session, provider_id, current_namespace)
            if current is None:
                return error_response("not_found", "Provider not found.", 404)
            if current.revision != expected_revision:
                return error_response(
                    "revision_conflict", "The provider changed in another client.", 409
                )
            reach = workspace_reach(db_session, current_namespace.workspace_id)
        discovery = discover_provider_models(
            {
                "provider": provider.provider_key,
                "api_base": provider.base_url,
                "api_key_env": credential.environment_variable,
                "api_key": credential.value,
                "models": existing_ids,
                "is_custom": bool((provider.options_json or {}).get("is_custom")),
                "network_reach": reach,
            }
        )
        detected = list(discovery.models) if discovery.source != "preserved" else []
        with database.immediate_session() as db_session:
            namespace, _access = scope(
                db_session,
                action=WorkspaceAction.MANAGE,
                run=True,
                workspace_id=namespace.workspace_id,
            )
            current = provider_in_namespace(db_session, provider_id, namespace)
            if current is None:
                return error_response("not_found", "Provider not found.", 404)
            if current.revision != expected_revision:
                return error_response(
                    "revision_conflict", "The provider changed in another client.", 409
                )
            known = set(
                db_session.scalars(
                    select(ProviderModel.model_id).where(ProviderModel.provider_id == provider_id)
                ).all()
            )
            added = []
            for model_id in detected:
                if model_id in known:
                    continue
                model = ProviderModel(
                    provider_id=provider_id,
                    model_id=model_id,
                    is_active=False,
                    is_default=False,
                    input_modalities_json=["text"],
                    output_modalities_json=["text"],
                    options_json={"discovery_source": discovery.source},
                )
                db_session.add(model)
                added.append(model_id)
            return jsonify(
                {
                    "detected": detected,
                    "added": added,
                    "preserved": sorted(known),
                    "source": discovery.source,
                    "endpoint": discovery.endpoint,
                    "warning": discovery.warning,
                }
            )

    @app.get("/api/v1/credentials")
    @require_scope("app.credentials.read")
    @scoped_errors
    def credential_list():
        with database.snapshot_session() as db_session:
            namespace, access = scope(db_session, action=WorkspaceAction.MANAGE_READ)
        return jsonify(
            {
                "items": auxiliary_profiles(database, paths, workspace_id=namespace.workspace_id),
                "workspace_id": namespace.workspace_id,
                "can_manage": management_allowed(access),
                "credential_backends": ["database", "environment", "keyring", "file"]
                if namespace.host_credentials_allowed
                else ["database"],
            }
        )

    @app.put("/api/v1/credentials/<credential_id>")
    @require_scope("app.credentials.write")
    @scoped_errors
    def credential_update(credential_id: str):
        profile = next(
            (item for item in AUXILIARY_CREDENTIALS if item["id"] == credential_id),
            None,
        )
        if profile is None:
            return error_response("not_found", "Credential setting not found.", 404)
        payload = CredentialUpdate.model_validate(request.get_json(silent=True) or {})
        submitted_key = str(payload.api_key or "").strip()
        if submitted_key and payload.clear:
            return error_response(
                "validation_error",
                "Choose either a replacement API key or remove the current key.",
                422,
            )
        if not submitted_key and not payload.clear and payload.credential_backend is None:
            return error_response(
                "validation_error",
                "Enter an API key, choose an external credential backend, or remove the saved credential.",
                422,
            )
        key = auxiliary_credential_key(credential_id)
        configured = None
        try:
            with database.immediate_session() as db_session:
                namespace, _access = scope(db_session, action=WorkspaceAction.MANAGE)
                references = auxiliary_reference_map(
                    db_session, workspace_id=namespace.workspace_id
                )
                current_reference = references.get(
                    credential_id,
                    database_reference(key),
                )
                if payload.clear:
                    delete_managed_reference(
                        db_session,
                        current_reference,
                        preserve_shared=False,
                        workspace_id=namespace.workspace_id,
                    )
                    set_auxiliary_reference(
                        db_session, credential_id, None, workspace_id=namespace.workspace_id
                    )
                else:
                    configured = configure_credential_reference(
                        db_session,
                        database,
                        paths,
                        key=key,
                        label=f"{profile['label']} API key",
                        current_reference=current_reference,
                        backend=payload.credential_backend or "database",
                        locator=payload.credential_reference or "",
                        secret_value=submitted_key,
                        delete_previous=payload.delete_previous_credential,
                        workspace_id=namespace.workspace_id,
                    )
                    set_auxiliary_reference(
                        db_session,
                        credential_id,
                        configured.reference,
                        workspace_id=namespace.workspace_id,
                    )
        except (ProviderScopeInvalid, AccessDenied, ActorAuthorizationDenied):
            raise
        except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as error:
            return error_response("credential_unavailable", str(error), 422)
        updated = next(
            item
            for item in auxiliary_profiles(database, paths, workspace_id=namespace.workspace_id)
            if item["id"] == credential_id
        )
        if configured is not None:
            updated["previous_credential_retained"] = configured.previous_credential_retained
        return jsonify(updated)
