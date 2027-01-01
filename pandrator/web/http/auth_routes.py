"""Signing in, the first account, and API tokens."""

from __future__ import annotations

import os
from datetime import timedelta

from flask import g, jsonify, request, session

from ..accounts.actor_authorization import require_actor_in_session
from ..accounts.api_schemas import PasswordChangeRequest, PasswordChangeResponse
from ..accounts.auth import (
    ALL_SCOPES,
    BOOTSTRAP_TOKEN_SECONDS,
    MANAGER_BROWSER_CLIENT_ID,
    MCP_BOOTSTRAP_SCOPES,
    check_sign_in_password,
    issue_manager_browser_token,
    normalize_scopes,
)
from ..accounts.auth_models import UserCredential
from ..accounts.auth_state import account_state_in_session
from ..accounts.browser_auth import (
    adopt_browser_session,
    establish_browser_session,
    revoke_browser_session,
)
from ..accounts.commands import (
    AccountCommandError,
    change_own_password_in_session,
    hash_new_password,
)
from ..accounts.credential_resources import default_personal_resources, require_delegation_resources
from ..accounts.installation_mode import installation_mode_in_session
from ..credentials.manager_credential import is_loopback_address as _is_loopback_address
from ..credentials.manager_credential import manager_credential_refusal
from ..db.models import utcnow
from .domain_blueprints import DomainBlueprints
from .http_serialization import model_payload as _model_dict
from .route_context import RouteContext
from .schemas import (
    BootstrapRequest,
    LoginRequest,
    ManagerBootstrapRequest,
    TokenCreateRequest,
)


def register_auth_routes(app: DomainBlueprints, context: RouteContext) -> None:
    services = context.services
    database = services.database
    auth = services.auth
    login_throttle = services.login_throttle
    account_login_throttle = services.account_login_throttle
    bootstrap = services.bootstrap
    error_response = context.guards.error_response
    require_scope = context.guards.require_scope

    def signed_in_browser(principal) -> bool:
        """A person's own sign-in: no token, no assistant, no guest link."""
        return (
            principal is not None
            and principal.kind == "owner_session"
            and principal.browser_session_id is not None
            and principal.client_id in (None, MANAGER_BROWSER_CLIENT_ID)
        )

    def has_password(user_id: str) -> bool:
        with database.snapshot_session() as db_session:
            credential = db_session.get(UserCredential, user_id)
            return credential is not None and bool(credential.password_hash)

    def refused_sign_in(outcome, code: str, message: str, status: int):
        """Say why a password check did not pass, and how long to wait."""
        if outcome.throttled:
            code, message, status = (
                "login_throttled",
                "Too many failed sign-in attempts. Try again later.",
                429,
            )
        response, status = error_response(
            code,
            message,
            status,
            {"retry_after_seconds": outcome.retry_after} if outcome.retry_after else None,
        )
        if outcome.retry_after:
            response.headers["Retry-After"] = str(outcome.retry_after)
        return response, status

    def check_password(login_name: str | None, password: str, collaboration: bool):
        return check_sign_in_password(
            auth,
            client_throttle=login_throttle,
            account_throttle=account_login_throttle,
            client_key=request.remote_addr or "unknown",
            login_name=login_name,
            password=password,
            collaboration=collaboration,
            remote_mode=services.remote_mode,
            security_event=context.guards.security_event,
        )

    @app.get("/api/v1/auth/status")
    def auth_status():
        principal = context.guards.principal()
        account = None
        if principal is not None and principal.user_id is not None:
            try:
                with database.snapshot_session() as account_session:
                    account = account_state_in_session(
                        account_session,
                        principal.user_id,
                        auth_revision=principal.auth_revision,
                    )
            except PermissionError:
                principal = None
        with database.snapshot_session() as mode_session:
            access_mode = installation_mode_in_session(mode_session)
        public_links = context.guards.app.extensions["pandrator_public_links"].status()
        guest = context.guards.project_link_context()
        remote_access = not _is_loopback_address(request.remote_addr)
        warning = ""
        if remote_access:
            warning = (
                "Remote access is active. Use an HTTPS reverse proxy and a strong, unique owner password."
                if request.is_secure
                else "Remote access is using plain HTTP. Put Pandrator behind HTTPS before sending passwords or provider credentials."
            )
        return jsonify(
            {
                "instance_id": services.identity.instance_id,
                "installation": access_mode.payload(),
                "initialized": auth.initialized(),
                "authenticated": principal is not None,
                "csrf_token": session.get("csrf_token")
                if principal is not None
                and principal.browser_session_id is not None
                and guest is None
                else None,
                "principal": (
                    {
                        "subject": principal.subject,
                        "kind": principal.kind,
                        "scopes": sorted(principal.scopes),
                        "client_id": principal.client_id,
                        "user_id": principal.user_id,
                        "auth_revision": principal.auth_revision,
                        "display_name": guest.link["label"]
                        if guest
                        else (account.display_name if account else None),
                        "login_name": None if guest else (account.login_name if account else None),
                        "role": (
                            "administrator"
                            if account.is_instance_admin and guest is None
                            else "user"
                        )
                        if account
                        else None,
                    }
                    if principal is not None
                    else None
                ),
                "remote_access": remote_access,
                "secure_transport": bool(request.is_secure),
                "security_warning": warning,
                "public_links": public_links,
                "project_link": guest.link if guest else None,
                "can_change_password": guest is None
                and signed_in_browser(principal)
                and principal is not None
                and principal.user_id is not None
                and has_password(principal.user_id),
            }
        )

    @app.post("/api/v1/auth/bootstrap")
    def auth_bootstrap():
        request.max_content_length = 8 * 1024
        payload = BootstrapRequest.model_validate(request.get_json(silent=True) or {})
        grant = bootstrap.consume_grant(payload.token)
        if grant is not None and grant.kind == "owner_session" and auth.collaboration_enabled():
            return error_response("login_required", "Sign in with your user account.", 401)
        if grant is None:
            return error_response(
                "invalid_bootstrap_token",
                "The local bootstrap token is invalid or expired.",
                401,
            )
        try:
            if grant.user_id is not None and grant.auth_revision is not None:
                with services.database.session() as db_session:
                    account = account_state_in_session(
                        db_session, grant.user_id, auth_revision=grant.auth_revision
                    )
            elif grant.subject == "owner" and grant.kind == "owner_session":
                # A local launch token can precede application construction.
                account = auth.initial_account()
            else:
                raise PermissionError("The bootstrap account identity is missing.")
            if not auth.solo_access_allowed(account.user_id, account.auth_revision):
                raise PermissionError("Named-account access is not enabled.")
            establish_browser_session(
                auth,
                account,
                subject=grant.subject,
                principal_kind=grant.kind,
                scopes=grant.scopes,
                client_id=grant.client_id,
            )
        except (PermissionError, ValueError):
            return error_response(
                "invalid_bootstrap_token", "The local bootstrap token is invalid or expired.", 401
            )
        return jsonify({"authenticated": True, "csrf_token": session["csrf_token"]})

    def manager_authentication_error():
        """Validate the Manager's loopback-only launch credential."""

        refusal = manager_credential_refusal(
            request.remote_addr, request.headers.get("Authorization", "")
        )
        if refusal is None:
            return None
        code, message, status = refusal
        return error_response(code, message, status)

    @app.post("/api/v1/auth/manager-browser-bootstrap")
    def auth_manager_browser_bootstrap():
        """Mint a full local-owner browser token for the trusted Manager."""

        authentication_error = manager_authentication_error()
        if authentication_error is not None:
            return authentication_error
        try:
            token = issue_manager_browser_token(auth, bootstrap)
        except PermissionError:
            return error_response(
                "administrator_required", "The initial Administrator is inactive.", 403
            )
        if token is None:
            return jsonify({"login_required": True})
        return jsonify(
            {
                "token": token,
                "expires_in_seconds": BOOTSTRAP_TOKEN_SECONDS,
                "scopes": sorted(ALL_SCOPES),
            }
        )

    @app.post("/api/v1/auth/manager-bootstrap")
    def auth_manager_bootstrap():
        """Mint a least-privilege automation token for the loopback Manager."""

        request.max_content_length = 8 * 1024
        authentication_error = manager_authentication_error()
        if authentication_error is not None:
            return authentication_error
        payload = ManagerBootstrapRequest.model_validate(request.get_json(silent=True) or {})
        try:
            account = auth.initial_account()
        except PermissionError:
            return error_response(
                "administrator_required", "The initial Administrator is inactive.", 403
            )
        extra_policy = normalize_scopes(
            os.environ.get("PANDRATOR_MCP_BOOTSTRAP_EXTRA_SCOPES", ""),
            allow_empty=True,
        )
        allowed = MCP_BOOTSTRAP_SCOPES | (
            extra_policy
            & frozenset(
                {
                    "app.credentials.read",
                    "app.credentials.write",
                }
            )
        )
        selected_scopes = normalize_scopes(payload.scopes) & allowed
        if not selected_scopes:
            return error_response(
                "scope_denied",
                "None of the requested scopes are allowed for Manager bootstrap.",
                403,
            )
        manager_instance_id = services.identity.manager_instance_id or "local-manager"
        return jsonify(
            {
                "token": bootstrap.issue(
                    subject=f"manager:{manager_instance_id}",
                    kind="manager_bootstrap",
                    scopes=selected_scopes,
                    client_id="pandrator-mcp-local",
                    user_id=account.user_id,
                    auth_revision=account.auth_revision,
                ),
                "expires_in_seconds": 120,
                "scopes": sorted(selected_scopes),
            }
        )

    @app.post("/api/v1/auth/login")
    def auth_login():
        request.max_content_length = 8 * 1024
        payload = LoginRequest.model_validate(request.get_json(silent=True) or {})
        outcome = check_password(payload.login_name, payload.password, auth.collaboration_enabled())
        if outcome.account is None:
            return refused_sign_in(
                outcome, "invalid_credentials", "The sign-in details are incorrect.", 401
            )
        try:
            establish_browser_session(
                auth,
                outcome.account,
                subject=f"user:{outcome.account.user_id}",
                principal_kind="owner_session",
                scopes=auth.browser_scopes(outcome.account),
            )
        except (PermissionError, ValueError):
            return error_response("invalid_credentials", "The sign-in details are incorrect.", 401)
        return jsonify({"authenticated": True, "csrf_token": session["csrf_token"]})

    @app.post("/api/v1/auth/password")
    @require_scope("app.write")
    def auth_password_change():
        # Two passwords of 1,024 characters, whatever the script and however they are escaped.
        request.max_content_length = 32 * 1024
        principal = context.guards.principal()
        assert principal is not None
        if context.guards.project_link_context() is not None or not signed_in_browser(principal):
            return error_response(
                "browser_session_required",
                "A password can be changed only in a signed-in browser session.",
                403,
            )
        assert principal.user_id is not None
        payload = PasswordChangeRequest.model_validate(request.get_json(silent=True) or {})
        if not has_password(principal.user_id):
            return error_response(
                "password_not_set",
                "This account has no password to change. "
                "A password setup link from Manage users sets the first one.",
                409,
            )
        collaboration = auth.collaboration_enabled()
        with database.snapshot_session() as account_session:
            account = account_state_in_session(account_session, principal.user_id)
        outcome = check_password(
            account.login_name if collaboration else None,
            payload.current_password,
            collaboration,
        )
        if outcome.account is None:
            return refused_sign_in(
                outcome, "current_password_wrong", "The present password is not right.", 403
            )
        if payload.new_password == payload.current_password:
            return error_response(
                "invalid_password", "The new password must differ from the present one.", 400
            )
        try:
            encoded = hash_new_password(payload.new_password)
            with database.immediate_session() as db_session:
                # The sign-in that asked must still stand when the password is saved.
                require_actor_in_session(
                    db_session,
                    context.guards.access_context().actor,
                    required_scopes={"app.write"},
                )
                change = change_own_password_in_session(
                    db_session,
                    principal.user_id,
                    checked_auth_revision=outcome.account.auth_revision,
                    encoded=encoded,
                    withdraw_access=payload.withdraw_access,
                    stop_work=payload.stop_work,
                    now=utcnow(),
                )
                issued = auth.browser_sessions.issue_in_session(
                    db_session,
                    principal.user_id,
                    change.auth_revision,
                    subject=f"user:{principal.user_id}",
                    principal_kind="owner_session",
                    scopes=auth.browser_scopes(outcome.account),
                )
        except AccountCommandError as error:
            return error_response(error.code, error.message, error.status_code, error.details)
        adopt_browser_session(issued.raw_token)
        context.guards.security_event("password_changed", 200)
        g.audit_resource_kind = "user"
        g.audit_resource_id = principal.user_id
        return jsonify(
            PasswordChangeResponse(
                authenticated=True,
                csrf_token=session["csrf_token"],
                access_withdrawn=payload.withdraw_access,
                withdrawn_assistants=change.withdrawn_assistants,
                withdrawn_tokens=change.withdrawn_tokens,
                withdrawn_links=change.withdrawn_links,
            ).model_dump(mode="json")
        )

    @app.post("/api/v1/auth/logout")
    @require_scope("app.write")
    def auth_logout():
        revoke_browser_session(auth)
        return jsonify({"authenticated": False})

    @app.get("/api/v1/auth/tokens")
    @require_scope("app.credentials.read")
    def token_list():
        principal = context.guards.principal()
        assert principal is not None
        return jsonify(
            {
                "items": [
                    _model_dict(
                        item,
                        (
                            "id",
                            "label",
                            "token_prefix",
                            "subject",
                            "scopes_json",
                            "expires_at",
                            "principal_kind",
                            "created_by",
                            "client_id",
                            "target_instance_id",
                            "canonical_origin",
                            "created_at",
                            "last_used_at",
                            "revoked_at",
                        ),
                    )
                    | {"current": item.id == principal.token_id}
                    for item in auth.list_tokens(actor=context.guards.access_context().actor)
                ]
            }
        )

    @app.post("/api/v1/auth/tokens")
    @require_scope("app.credentials.write")
    def token_create():
        principal = context.guards.principal()
        assert principal is not None
        if principal.kind != "owner_session" or principal.browser_session_id is None:
            return error_response(
                "browser_session_required",
                "API tokens can be created only in a signed-in browser session; "
                "to create one on the command line, run 'pandrator auth token create'.",
                403,
            )
        payload = TokenCreateRequest.model_validate(request.get_json(silent=True) or {})
        identity = services.identity.snapshot(observed_origin=request.url_root)
        expires_at = (
            utcnow() + timedelta(days=payload.expires_in_days)
            if payload.expires_in_days is not None
            else None
        )
        try:
            actor = context.guards.access_context().actor
            selected_scopes = normalize_scopes(payload.scopes)
            if not selected_scopes <= actor.scopes:
                raise PermissionError("The requested scopes exceed this credential.")
            with database.immediate_session() as token_session:
                require_actor_in_session(
                    token_session,
                    actor,
                    required_scopes=selected_scopes | {"app.credentials.write"},
                )
                resources = require_delegation_resources(
                    token_session, actor, default_personal_resources(token_session, actor.user_id)
                )
                token, raw = auth.create_api_token_in_session(
                    token_session,
                    payload.label,
                    scopes=payload.scopes,
                    expires_at=expires_at,
                    created_by=principal.subject,
                    target_instance_id=identity.instance_id,
                    canonical_origin=identity.canonical_origin,
                    user_id=principal.user_id,
                    auth_revision=principal.auth_revision,
                    resource_grants=resources,
                )
        except PermissionError:
            return error_response(
                "scope_denied", "This credential cannot approve the requested token.", 403
            )
        return (
            jsonify(
                {
                    "id": token.id,
                    "label": token.label,
                    "token": raw,
                    "subject": token.subject,
                    "scopes": list(token.scopes_json or []),
                    "expires_at": (token.expires_at.isoformat() if token.expires_at else None),
                    "target_instance_id": token.target_instance_id,
                }
            ),
            201,
        )

    @app.delete("/api/v1/auth/tokens/<token_id>")
    @require_scope("app.credentials.write")
    def token_revoke(token_id: str):
        try:
            auth.revoke_token(token_id, actor=context.guards.access_context().actor)
        except KeyError:
            return error_response("not_found", "API token not found.", 404)
        return "", 204
