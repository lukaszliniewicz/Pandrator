"""Authenticated loopback Flask adapter for manager application use cases."""

from __future__ import annotations

import hashlib
import hmac
import html
import logging
import threading
import time
from contextlib import nullcontext
from functools import partial, wraps
from io import BytesIO
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from flask import (
    Flask,
    g,
    jsonify,
    make_response,
    redirect,
    request,
    send_file,
    send_from_directory,
)
from pydantic import ValidationError
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

from .._version import __version__
from ..application import ManagerApplication
from ..application_runtime import ApplicationRuntime
from ..application_work import WAIT_SECONDS, concerns_pandrator
from ..assistant_bridge import launcher_missing, stdio_entry, stdio_unavailable
from ..auth import (
    ManagerAutomationRateLimiter,
    ManagerAutomationService,
    RecoverySessionManager,
    derive_browser_session_keys,
)
from ..autostart import (
    START_AT_LOGIN_SETTING,
    read_start_at_login_preference,
)
from ..control_files import is_loopback
from ..diagnostics import build_diagnostic_bundle
from ..errors import ConflictError, ManagerError, NotFoundError
from ..measurements import header as measurements_header
from ..models import API_VERSION, OperationKind, OperationPlan
from ..network import LOCAL_HOST_NAMES, EndpointExposure
from ..planning import PlannerValidationError
from ..runtime_specs import (
    PANDRATOR_API_SERVICE,
    PANDRATOR_MCP_SERVICE,
    PANDRATOR_SERVICE_STOP_ORDER,
    PANDRATOR_WORKER_SERVICES,
    runtime_python,
)
from ..supervisor import READ_WAIT_SECONDS, ProcessSupervisor
from .consent import SCOPE_WORDS, consent_page, duration_words
from .openapi import build_openapi
from .schemas import (
    ApplicationNetworkRequest,
    AutomationEnrollmentGrantRequest,
    AutomationTokenRequest,
    AutostartRequest,
    LegacyImportRequest,
    OperationRequest,
    PlanRequest,
    RecoveryExchangeRequest,
    ReleasePlanRequest,
    RuntimeRequest,
    UninstallPlanRequest,
)

RECOVERY_COOKIE = "pandrator_manager_session"


logger = logging.getLogger(__name__)


def _scoped_recovery_cookie_name(
    security_context: str,
) -> str:
    return f"{RECOVERY_COOKIE}_{security_context}"


def _host_name(value: str) -> str:
    try:
        return str(urlsplit(f"//{value}").hostname or "")
    except ValueError:
        return ""


def _accepted_origins(exposure: EndpointExposure) -> tuple[str, ...]:
    """Where a page of this Manager can come from, for a request to an accepted host.

    It is the public address, or the very host that was asked for: a trusted
    name, or a local one when the browser is on this computer. Behind an HTTPS
    proxy only the browser on this computer comes without HTTPS.
    """

    public = (str(exposure.public_url),) if exposure.public_url else ()
    name, scheme = _host_name(request.host).lower().rstrip("."), request.scheme
    if name in LOCAL_HOST_NAMES:
        if not is_loopback(request.remote_addr):
            return public
    elif exposure.secure_cookies:
        scheme = "https"
    return public if name == exposure.public_hostname else (*public, f"{scheme}://{request.host}")


def _same_origin(origin: str, accepted: str) -> bool:
    try:
        first, second = urlsplit(origin), urlsplit(accepted)
        return (
            first.scheme in {"http", "https"}
            and first.scheme == second.scheme
            and first.hostname == second.hostname
            and first.port == second.port
        )
    except ValueError:
        return False


def _accepted_language(value: str | None) -> str | None:
    """The interface language a plan was asked for, from Accept-Language."""

    for item in str(value or "").split(","):
        tag = item.split(";", 1)[0].strip().lower().replace("_", "-")
        if not tag or tag == "*":
            continue
        return tag[:32]
    return None


def _tail(path: Path, maximum_bytes: int) -> str:
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(max(0, size - maximum_bytes))
            payload = handle.read(maximum_bytes)
    except FileNotFoundError:
        return ""
    return payload.decode("utf-8", errors="replace")


def create_api(
    application: ManagerApplication,
    supervisor: ProcessSupervisor,
    *,
    client_secret: str,
    recovery_sessions: RecoverySessionManager | None = None,
    shutdown_callback: Callable[[], None] | None = None,
    shutdown_event: threading.Event | None = None,
    manager_exposure: EndpointExposure | None = None,
    application_exposure: EndpointExposure | None = None,
    application_environment: dict[str, str] | None = None,
    automation_rate_limiter: ManagerAutomationRateLimiter | None = None,
) -> Flask:
    api = Flask(
        "pandrator_manager",
        static_folder=None,
    )
    api.config.update(
        MAX_CONTENT_LENGTH=1024 * 1024,
    )
    selected_manager_exposure = manager_exposure or EndpointExposure(port=0)
    if selected_manager_exposure.proxy_hops:
        api.wsgi_app = ProxyFix(
            api.wsgi_app,
            x_for=selected_manager_exposure.proxy_hops,
            x_proto=selected_manager_exposure.proxy_hops,
            x_host=selected_manager_exposure.proxy_hops,
            x_port=selected_manager_exposure.proxy_hops,
        )
    security_context, csrf_secret = derive_browser_session_keys(
        client_secret,
        selected_manager_exposure.model_dump(mode="json"),
    )
    session_cookie_name = _scoped_recovery_cookie_name(security_context)
    if recovery_sessions is None:
        private_http = selected_manager_exposure.mode.value == "private_network"
        sessions = RecoverySessionManager(
            store=application.store,
            security_context=security_context,
            csrf_secret=csrf_secret,
            session_ttl_seconds=12 * 60 * 60,
            remembered_idle_ttl_seconds=(7 * 24 * 60 * 60 if private_http else 30 * 24 * 60 * 60),
            remembered_absolute_ttl_seconds=(
                30 * 24 * 60 * 60 if private_http else 90 * 24 * 60 * 60
            ),
        )
    else:
        sessions = recovery_sessions
    recovery_static = Path(__file__).resolve().parent.parent / "recovery_ui" / "static"
    mutation_lock = threading.Lock()
    # For requests that only ask something to end: they must not wait for what
    # they are to end, and the first start of an engine lasts up to half an hour.
    ending_lock = threading.Lock()
    # For plans, recovery sessions and automation revocations: they do not
    # change running services, so an engine's first start does not hold them.
    # One lock keeps requests with the same idempotency key in order.
    planning_lock = threading.Lock()
    api_shutdown = shutdown_event if shutdown_event is not None else threading.Event()
    application_runtime = ApplicationRuntime(
        application,
        supervisor,
        client_secret=client_secret,
        manager_exposure=selected_manager_exposure,
        exposure=application_exposure or EndpointExposure(port=8097),
        environment=application_environment,
        shutdown_event=api_shutdown,
        exclusive=mutation_lock,
    )
    application.planner.running_work = application_runtime.work.items
    # Keys of requests to stop something that have no answer yet.
    arrived: set[str] = set()
    arrival_lock = threading.Lock()
    # Idempotency keys being worked on across all lock groups, with the
    # request of each and the lock of the group working on it.
    active_keys: dict[str, tuple[dict[str, Any], threading.Lock]] = {}
    automation = ManagerAutomationService(
        application.store,
        manager_instance_id=str(application.instance_id or ""),
        canonical_recovery_origin=str(selected_manager_exposure.public_url or ""),
        enabled=(selected_manager_exposure.mode.value == "https_proxy"),
    )
    recovery_rate_limiter = automation_rate_limiter or ManagerAutomationRateLimiter()

    automation_read_endpoints = {
        "status",
        "computer",
        "updates",
        "assistant_command",
        "inventory",
        "capabilities",
        "components",
        "component",
        "doctor",
        "library_check",
        "services",
        "service",
        "application_status",
        "releases",
        "manager_update",
        "operation",
        "operation_tasks",
        "operation_speech_check",
        "activity",
        "automation_principal",
    }
    automation_plan_endpoints = {
        "plans",
        "release_plans",
        "retry_operation",
        "start_library_check",
    }
    automation_runtime_endpoints = {
        "application_start",
        "application_stop",
        "application_restart",
        "runtime_start",
        "runtime_stop",
        "runtime_restart",
    }
    automation_mutate_endpoints = {
        "cancel_operation",
    }

    def automation_scope_for_request() -> str | None:
        endpoint = str(request.endpoint or "")
        if endpoint == "operations":
            return "manager.read" if request.method == "GET" else "manager.mutate"
        if endpoint in automation_read_endpoints:
            return "manager.read"
        if endpoint in automation_plan_endpoints:
            return "manager.read"
        if endpoint in automation_runtime_endpoints:
            return "manager.runtime"
        if endpoint in automation_mutate_endpoints:
            return "manager.mutate"
        return None

    def refuse_uninstalling_by_clients(plan: OperationPlan) -> None:
        """Whoever planned it, only a person starts an uninstallation, by whatever name."""

        principal = getattr(g, "manager_automation_principal", None)
        program = plan.desired.get("pandrator")
        goes = plan.kind is OperationKind.UNINSTALL or (program is not None and not program.present)
        if principal is not None and goes:
            raise ManagerError(
                "automation_route_denied",
                "Pandrator is uninstalled by a person, in the Manager.",
                http_status=403,
            )

    def session_policy() -> dict:
        return {
            "mode": selected_manager_exposure.mode.value,
            "insecure_private_http": (selected_manager_exposure.mode.value == "private_network"),
            "transient_ttl_seconds": sessions.session_ttl_seconds,
            "remembered_idle_ttl_seconds": (sessions.remembered_idle_ttl_seconds),
            "remembered_absolute_ttl_seconds": (sessions.remembered_absolute_ttl_seconds),
        }

    def session_payload(selected) -> dict:
        active_sessions = sessions.sessions(selected.session_id)
        return {
            "csrf_token": selected.csrf_token,
            "session": {
                "id": selected.record_id,
                "remembered": selected.remembered,
                "created_at": selected.created_at,
                "last_seen_at": selected.last_seen_at,
                "expires_at": selected.expires_at,
                "absolute_expires_at": selected.absolute_expires_at,
                "user_agent": selected.user_agent,
            },
            "active_session_count": len(active_sessions),
            "policy": session_policy(),
        }

    def set_session_cookie(response, selected) -> None:
        max_age = None
        if selected.remembered:
            max_age = max(
                1,
                int(selected.absolute_expires_at - time.time()),
            )
        response.set_cookie(
            session_cookie_name,
            selected.session_id,
            httponly=True,
            secure=selected_manager_exposure.secure_cookies,
            samesite="Strict",
            path="/",
            max_age=max_age,
        )

    def clear_session_cookie(response) -> None:
        response.delete_cookie(
            session_cookie_name,
            secure=selected_manager_exposure.secure_cookies,
            httponly=True,
            samesite="Strict",
            path="/",
        )

    def request_session():
        scoped_session_id = request.cookies.get(session_cookie_name)
        return sessions.authenticate(scoped_session_id), scoped_session_id is not None

    @api.after_request
    def security_headers(response):
        if application.instance_id:
            response.headers["X-Pandrator-Manager-Instance"] = application.instance_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        # A page may set its own: without any referrer a browser does not say where a form
        # comes from, and the check of the origin refuses it.
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Permissions-Policy"] = "camera=(), geolocation=(), microphone=()"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; "
            "img-src 'self' data:; connect-src 'self'; "
            "style-src 'self'; script-src 'self'"
        )
        if selected_manager_exposure.secure_cookies and request.is_secure:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        if request.path.startswith("/recovery"):
            response.headers["Cache-Control"] = "no-store"
        if request.path in {
            "/v1/session",
            "/v1/browser-sessions",
            "/v1/recovery/exchange",
            "/v1/diagnostics/bundle",
        } or request.path.startswith("/v1/automation/"):
            response.headers["Cache-Control"] = "no-store"
        principal = getattr(
            g,
            "manager_automation_principal",
            None,
        )
        if isinstance(principal, dict) and request.method == "GET" and response.status_code < 400:
            # The activity shows what was done; what was looked at is in the log.
            logger.info(
                "Client %s read %s: %d",
                str(principal.get("client_id") or "")[:80],
                request.path[:300],
                response.status_code,
            )
        elif isinstance(principal, dict):
            application.context.event_sink.emit(
                "automation.request",
                {
                    "subject": str(principal.get("subject") or "")[:200],
                    "client_id": str(principal.get("client_id") or "")[:80],
                    "scopes": list(principal.get("scopes") or ()),
                    "method": request.method,
                    "path": request.path[:300],
                    "status_code": response.status_code,
                    "request_id": str(request.headers.get("X-Request-ID") or "")[:120],
                    "traceparent": str(request.headers.get("traceparent") or "")[:160],
                },
            )
        return response

    def idempotent(
        handler,
        *,
        lock: threading.Lock = mutation_lock,
        before: Callable[[], None] | None = None,
    ):
        """Answer a repeated request with the first answer.

        ``before`` runs ahead of the lock, once for each key: a repetition
        that overtakes the answer must not act a second time.
        """

        @wraps(handler)
        def wrapped(*args, **kwargs):
            if request.method in {"GET", "HEAD", "OPTIONS"}:
                return handler(*args, **kwargs)
            key = request.headers.get("Idempotency-Key", "").strip()
            if not key:
                return (
                    jsonify(
                        error={
                            "code": "idempotency_key_required",
                            "message": "Idempotency-Key is required.",
                        }
                    ),
                    400,
                )

            def redact(value):
                if isinstance(value, dict):
                    return {
                        str(key): (
                            "<redacted>"
                            if any(
                                marker in str(key).lower()
                                for marker in ("password", "secret", "token")
                            )
                            else redact(item)
                        )
                        for key, item in value.items()
                    }
                if isinstance(value, list):
                    return [redact(item) for item in value]
                return value

            request_payload = {
                "method": request.method,
                "path": request.path,
                "body": redact(request.get_json(silent=True)),
            }

            record_answer = request.path not in {
                "/v1/recovery-sessions",
                "/v1/application/launch",
            }

            def answer(wait_lock: threading.Lock | None = None):
                with wait_lock or lock:
                    if record_answer:
                        replay = application.store.api_idempotency_result(
                            key,
                            request_payload,
                        )
                        if replay is not None:
                            payload, status_code = replay
                            return jsonify(payload), status_code
                    result = make_response(handler(*args, **kwargs))
                    if record_answer and result.status_code < 400:
                        payload = result.get_json(silent=True)
                        if isinstance(payload, dict):
                            application.store.record_api_idempotency(
                                key,
                                request_payload,
                                payload,
                                result.status_code,
                            )
                    return result

            with arrival_lock:
                active = active_keys.get(key)
                if active is not None and active[0] != request_payload:
                    raise ConflictError("Idempotency key was already used for a different request.")
                owner = active is None
                active_lock = active[1] if active is not None else None
                if owner:
                    active_keys[key] = (request_payload, lock)
            try:
                if active is not None:
                    if record_answer:
                        replay = application.store.api_idempotency_result(
                            key,
                            request_payload,
                        )
                        if replay is not None:
                            payload, status_code = replay
                            return jsonify(payload), status_code
                    return answer(active_lock)
                if before is None:
                    return answer()
                with arrival_lock:
                    first = (
                        application.store.api_idempotency_result(key, request_payload) is None
                        and key not in arrived
                    )
                    if first:
                        arrived.add(key)
                if not first:
                    return answer()
                try:
                    before()
                    return answer()
                finally:
                    with arrival_lock:
                        arrived.discard(key)
            finally:
                if owner:
                    with arrival_lock:
                        active_keys.pop(key, None)

        return wrapped

    @api.before_request
    def enforce_boundary():
        if not selected_manager_exposure.remote_enabled and not is_loopback(request.remote_addr):
            return jsonify(error={"code": "loopback_required"}), 403
        host = _host_name(request.host).lower().rstrip(".")
        if host not in selected_manager_exposure.allowed_hosts:
            return jsonify(error={"code": "invalid_host"}), 400
        origin = request.headers.get("Origin")
        if origin and not any(
            _same_origin(origin, accepted)
            for accepted in _accepted_origins(selected_manager_exposure)
        ):
            return jsonify(error={"code": "invalid_origin"}), 403

        public = {
            "health",
            "recovery_index",
            "recovery_asset",
            "recovery_exchange",
            "automation_identity",
            "automation_token",
        }
        if request.endpoint in public:
            return None
        authorization = request.headers.get("Authorization", "")
        bearer = authorization[7:] if authorization.startswith("Bearer ") else ""
        bearer_valid = (
            bool(bearer)
            and is_loopback(request.remote_addr)
            and hmac.compare_digest(bearer, client_secret)
        )
        automation_principal = (
            None if bearer_valid or not bearer else automation.authenticate(bearer)
        )
        selected_session, scoped_cookie_present = request_session()
        requires_csrf = request.method not in {"GET", "HEAD", "OPTIONS"}
        supplied_csrf = request.headers.get("X-CSRF-Token", "")
        if request.endpoint == "automation_authorize" and request.method == "POST":
            supplied_csrf = str(request.form.get("csrf_token") or supplied_csrf)
        session_valid = selected_session is not None and (
            not requires_csrf
            or hmac.compare_digest(
                selected_session.csrf_token,
                supplied_csrf,
            )
        )
        g.recovery_session = selected_session if session_valid else None
        g.manager_bearer_authenticated = bearer_valid
        g.manager_automation_principal = automation_principal
        if automation_principal is not None:
            retry_after = recovery_rate_limiter.consume(
                str(automation_principal.get("client_id") or "")
            )
            if retry_after is not None:
                response = jsonify(
                    error={
                        "code": "automation_rate_limited",
                        "message": ("The Manager recovery client exceeded its request rate limit."),
                    }
                )
                response.status_code = 429
                response.headers["Retry-After"] = str(retry_after)
                return response
            required_scope = automation_scope_for_request()
            if required_scope is None:
                return (
                    jsonify(
                        error={
                            "code": "automation_route_denied",
                            "message": (
                                "This Manager route is not available to automation principals."
                            ),
                        }
                    ),
                    403,
                )
            if required_scope not in set(automation_principal.get("scopes") or ()):
                return (
                    jsonify(
                        error={
                            "code": "scope_denied",
                            "message": (
                                f"The Manager automation principal lacks {required_scope}."
                            ),
                        }
                    ),
                    403,
                )
            return None
        if not bearer_valid and not session_valid:
            response = (
                consent_page(
                    "Sign in to the Manager first",
                    "<p>Run <code>pandrator-manager open --recovery</code> on the computer where Pandrator is "
                    "installed and open the link it prints in this browser. Then open the address "
                    "that brought you here again.</p>",
                )
                if request.endpoint == "automation_authorize" and request.method == "GET"
                else jsonify(error={"code": "authentication_required"})
            )
            if scoped_cookie_present and selected_session is None:
                clear_session_cookie(response)
            return response, 401
        return None

    @api.errorhandler(ManagerError)
    def manager_error(error: ManagerError):
        return (
            jsonify(
                error={
                    "code": error.code,
                    "message": error.message,
                    "details": error.details or {},
                }
            ),
            error.http_status,
        )

    @api.errorhandler(ValidationError)
    def validation_error(error: ValidationError):
        return (
            jsonify(
                error={
                    "code": "invalid_request",
                    "message": "Request validation failed.",
                    "details": error.errors(
                        include_url=False,
                        include_context=False,
                    ),
                }
            ),
            400,
        )

    @api.errorhandler(HTTPException)
    def http_error(error: HTTPException):
        return (
            jsonify(
                error={
                    "code": error.name.lower().replace(" ", "_"),
                    "message": error.description,
                }
            ),
            int(error.code or 500),
        )

    @api.errorhandler(Exception)
    def unexpected_error(error: Exception):
        logging.exception("Unhandled manager API error", exc_info=error)
        return (
            jsonify(
                error={
                    "code": "internal_error",
                    "message": "The manager could not complete the request.",
                }
            ),
            500,
        )

    @api.get("/v1/health")
    def health():
        return jsonify(
            status="ok",
            service="pandrator-manager",
            protocol_version=API_VERSION,
            version=__version__,
            instance_id=application.instance_id,
        )

    @api.get("/v1/automation/identity")
    def automation_identity():
        return jsonify(automation.identity())

    @api.route(
        "/v1/automation/authorize",
        methods=["GET", "POST"],
    )
    def automation_authorize():
        if request.method == "GET":
            try:
                pending = automation.begin_authorization(
                    {
                        "client_id": request.args.get("client_id"),
                        "client_name": request.args.get("client_name"),
                        "subject": request.args.get("subject"),
                        "application_instance_id": request.args.get("application_instance_id"),
                        "canonical_application_origin": request.args.get(
                            "canonical_application_origin"
                        ),
                        "canonical_recovery_origin": request.args.get("canonical_recovery_origin"),
                        "requested_scopes": request.args.get(
                            "scope",
                            "",
                        ),
                        "expires_in_seconds": request.args.get(
                            "expires_in_seconds",
                            "604800",
                        ),
                        "code_challenge": request.args.get("code_challenge"),
                        "code_challenge_method": request.args.get("code_challenge_method"),
                        "redirect_uri": request.args.get("redirect_uri"),
                        "state": request.args.get("state"),
                    }
                )
            except (PermissionError, ValueError) as error:
                return (
                    jsonify(
                        error={
                            "code": "invalid_automation_request",
                            "message": str(error),
                        }
                    ),
                    400,
                )
            selected_session = g.recovery_session
            allowed = "".join(f"<li>{SCOPE_WORDS[scope]}</li>" for scope in pending.scopes)
            return consent_page(
                "Let this assistant manage Pandrator?",
                (
                    f"<p><strong>{html.escape(pending.client_name)}</strong> asks for access to "
                    f"the Manager at {html.escape(pending.canonical_recovery_origin)}, as the "
                    f"account {html.escape(pending.subject)} of "
                    f"{html.escape(pending.canonical_application_origin)}. For "
                    f"{duration_words(pending.expires_in_seconds)} it could:</p>"
                    f"<ul>{allowed}</ul>"
                    "<p>It cannot uninstall Pandrator, delete your projects, change who can reach "
                    "Pandrator over the network, or read your files. To end its access sooner, run "
                    "<code>pandrator-manager automation-client revoke</code>.</p>"
                    '<form method="post" action="/v1/automation/authorize">'
                    f'<input type="hidden" name="authorization_nonce" value="{html.escape(pending.nonce)}">'
                    f'<input type="hidden" name="csrf_token" value="{html.escape(selected_session.csrf_token)}">'
                    '<button class="button primary" name="decision" '
                    'value="approve" type="submit">Allow</button> '
                    '<button class="button secondary" name="decision" '
                    'value="deny" type="submit">Refuse</button></form>'
                ),
            )

        nonce = str(request.form.get("authorization_nonce") or "")
        decision = str(request.form.get("decision") or "")
        try:
            if decision == "approve":
                pending, grant_code = automation.approve(nonce)
                callback = automation.callback_url(
                    pending,
                    code=grant_code,
                )
            else:
                pending = automation.deny(nonce)
                if pending is None:
                    raise ValueError("The Manager automation authorization expired.")
                callback = automation.callback_url(
                    pending,
                    error="access_denied",
                )
        except (PermissionError, ValueError) as error:
            return (
                jsonify(
                    error={
                        "code": "invalid_automation_request",
                        "message": str(error),
                    }
                ),
                400,
            )
        if callback.startswith("urn:"):
            return consent_page(
                "One more step",
                f"<p><code>{html.escape(callback)}</code></p>"
                "<p>Copy this line into the terminal where the sign-in was started.</p>",
            )
        return redirect(callback, code=302)

    @api.post("/v1/automation/enrollment-grants")
    def automation_enrollment_grant():
        payload = AutomationEnrollmentGrantRequest.model_validate(
            request.get_json(silent=False) or {}
        )
        try:
            result = automation.create_grant(payload.model_dump(mode="python"))
        except PermissionError as error:
            return (
                jsonify(
                    error={
                        "code": "automation_disabled",
                        "message": str(error),
                    }
                ),
                403,
            )
        except ValueError as error:
            return (
                jsonify(
                    error={
                        "code": "invalid_automation_request",
                        "message": str(error),
                    }
                ),
                400,
            )
        return jsonify(result), 201

    @api.post("/v1/automation/token")
    def automation_token():
        payload = AutomationTokenRequest.model_validate(request.get_json(silent=False) or {})
        try:
            result = automation.exchange(payload.model_dump(mode="python"))
        except PermissionError as error:
            return (
                jsonify(
                    error={
                        "code": "automation_disabled",
                        "message": str(error),
                    }
                ),
                403,
            )
        except (UnicodeError, ValueError) as error:
            return (
                jsonify(
                    error={
                        "code": "invalid_grant",
                        "message": str(error),
                    }
                ),
                400,
            )
        return jsonify(result)

    @api.get("/v1/automation/assistant-command")
    def assistant_command():
        """The command an assistant on this computer starts; it holds no key."""

        layout = application.context.layout
        command, arguments = stdio_entry(layout)
        reason = stdio_unavailable(layout, runtime_python(layout))
        if launcher_missing(layout):
            reason = "The Manager's launcher is missing; repair the installation."
        return jsonify(
            server_name="pandrator",
            command=command,
            args=arguments,
            ready=reason is None,
            reason=reason,
        )

    @api.get("/v1/automation/principal")
    def automation_principal():
        principal = getattr(
            g,
            "manager_automation_principal",
            None,
        )
        if not isinstance(principal, dict):
            return (
                jsonify(
                    error={
                        "code": "automation_authentication_required",
                        "message": ("A Manager recovery automation credential is required."),
                    }
                ),
                401,
            )
        return jsonify(automation.project_principal(principal))

    @api.get("/v1/automation/clients")
    def automation_clients():
        if g.recovery_session is None and not g.manager_bearer_authenticated:
            return (
                jsonify(
                    error={
                        "code": "owner_control_required",
                        "message": (
                            "An authorized recovery browser or local Manager client is required."
                        ),
                    }
                ),
                403,
            )
        return jsonify(items=automation.clients())

    @api.delete("/v1/automation/clients/<client_id>")
    @partial(idempotent, lock=planning_lock)
    def automation_client_revoke(client_id: str):
        if g.recovery_session is None and not g.manager_bearer_authenticated:
            return (
                jsonify(
                    error={
                        "code": "owner_control_required",
                        "message": (
                            "An authorized recovery browser or local Manager client is required."
                        ),
                    }
                ),
                403,
            )
        if not automation.revoke(client_id):
            raise NotFoundError(
                "Manager automation client was not found.",
                {"client_id": client_id},
            )
        return jsonify(revoked=True, client_id=client_id)

    def autostart_payload() -> dict:
        layout = application.context.layout
        from ..tray_autostart import tray_autostart_status

        status = tray_autostart_status(layout)
        preference = read_start_at_login_preference(layout)
        installed = bool(status.get("installed"))
        return {
            # What the computer will do, also after a change that failed.
            "enabled": installed,
            "stored": preference,
            "installed": installed,
            "supported": bool(status.get("supported", True)),
            "path": status.get("path"),
        }

    @api.get("/v1/status")
    def status():
        return jsonify(application.status().model_dump(mode="json"))

    @api.get("/v1/autostart")
    def autostart():
        return jsonify(autostart_payload())

    @api.put("/v1/autostart")
    @idempotent
    def autostart_update():
        payload = AutostartRequest.model_validate(request.get_json(silent=True) or {})
        if payload.enabled is not None:
            layout = application.context.layout
            from ..tray_autostart import configure_tray_autostart

            try:
                configure_tray_autostart(
                    layout,
                    enabled=bool(payload.enabled),
                )
            except OSError as error:
                raise ManagerError(
                    "autostart_failed",
                    f"The computer refused to change what starts at login: {error}",
                    http_status=409,
                ) from error
            application.store.save_setting(
                START_AT_LOGIN_SETTING,
                bool(payload.enabled),
            )
        return jsonify(autostart_payload())

    @api.get("/v1/computer")
    def computer():
        return jsonify(
            computer=application.computer.describe(application.context.layout.root),
            measurements=measurements_header(),
        )

    @api.get("/v1/updates")
    def updates():
        return jsonify(application.updates.read(refresh=request.args.get("refresh") == "1"))

    @api.get("/v1/inventory")
    def inventory():
        return jsonify(
            health={
                "status": "ok",
                "service": "pandrator-manager",
                "protocol_version": API_VERSION,
                "version": __version__,
                "instance_id": application.instance_id,
            },
            status=application.status().model_dump(mode="json"),
            components=application.list_components(),
            services=application_runtime.service_entries(
                supervisor.snapshot(wait_seconds=READ_WAIT_SECONDS)
            ),
        )

    @api.get("/v1/capabilities")
    def capabilities():
        status_payload = application.status()
        return jsonify(
            manager_version=status_payload.manager_version,
            api_versions=status_payload.api_versions,
            schema_version=status_payload.schema_version,
            features=list(status_payload.capabilities),
            tray_required=False,
        )

    @api.get("/v1/openapi.json")
    def openapi():
        return jsonify(build_openapi(session_cookie=session_cookie_name))

    @api.get("/v1/components")
    def components():
        if request.args.get("summary") == "1":
            return jsonify(items=application.summarize_components())
        items = application.list_components()
        # The whole list is large and seldom changes. When it was looked at is
        # not a change, so it is left out of the tag.
        tag = hashlib.sha256(
            api.json.dumps(
                [
                    {**item, "inspection": {**item.get("inspection", {}), "inspected_at": None}}
                    for item in items
                ]
            ).encode()
        ).hexdigest()
        unchanged = request.if_none_match.contains_weak(tag)
        response = make_response("", 304) if unchanged else jsonify(items=items)
        response.set_etag(tag, weak=True)
        return response

    @api.get("/v1/doctor")
    def doctor():
        return jsonify(
            application.doctor(supervisor=supervisor, stop=api_shutdown).model_dump(mode="json")
        )

    @api.post("/v1/doctor/library")
    def start_library_check():
        return jsonify(application.start_library_check(stop=api_shutdown))

    @api.get("/v1/doctor/library")
    def library_check():
        return jsonify(application.library_check_status())

    @api.get("/v1/diagnostics/bundle")
    def diagnostics_bundle():
        bundle = build_diagnostic_bundle(application, supervisor, stop=api_shutdown)
        return send_file(
            BytesIO(bundle.payload),
            mimetype="application/zip",
            as_attachment=True,
            download_name=bundle.filename,
            max_age=0,
        )

    @api.get("/v1/legacy")
    def legacy():
        report = application.legacy_report()
        return jsonify(
            available=report is not None,
            report=(report.model_dump(mode="json") if report is not None else None),
        )

    @api.post("/v1/legacy/import")
    @idempotent
    def legacy_import():
        payload = LegacyImportRequest.model_validate(request.get_json(silent=False) or {})
        return jsonify(
            application.import_legacy(
                source_digest=payload.source_digest,
                confirmed=payload.confirmed,
            )
        )

    @api.get("/v1/components/<component_id>")
    def component(component_id: str):
        item = next(
            (
                value
                for value in application.list_components()
                if value["definition"]["id"] == component_id
            ),
            None,
        )
        if item is None:
            raise NotFoundError(
                "Component was not found.",
                {"component_id": component_id},
            )
        return jsonify(item)

    @api.get("/v1/services")
    def services():
        return jsonify(
            items=application_runtime.service_entries(
                supervisor.snapshot(wait_seconds=READ_WAIT_SECONDS)
            )
        )

    @api.get("/v1/services/<service_id>")
    def service(service_id: str):
        item = next(
            (
                value
                for value in supervisor.snapshot(wait_seconds=READ_WAIT_SECONDS)
                if value.id == service_id
            ),
            None,
        )
        if item is None:
            raise NotFoundError(
                "Managed service was not found.",
                {"service_id": service_id},
            )
        return jsonify(application_runtime.service_entries([item])[0])

    def lifecycle_guard(action: str):
        def decorate(handler):
            @wraps(handler)
            def wrapped(*args, **kwargs):
                with application_runtime.lifecycle(action):
                    return handler(*args, **kwargs)

            return wrapped

        return decorate

    @api.get("/v1/application")
    def application_status():
        return jsonify(application_runtime.snapshot())

    @api.post("/v1/application/start")
    @idempotent
    def application_start():
        return jsonify(application_runtime.start())

    @api.get("/v1/application/work")
    def application_work():
        """What a stop would interrupt, so that a person can decide."""
        return jsonify(items=application_runtime.work.items(), wait_seconds=WAIT_SECONDS)

    @api.post("/v1/application/work/end-wait")
    @partial(idempotent, lock=ending_lock)
    def application_end_wait():
        application_runtime.work.hurry()
        return jsonify(status="ending")

    def stop_without_waiting() -> None:
        supervisor.request_stop(PANDRATOR_SERVICE_STOP_ORDER)
        application_runtime.work.hurry()

    @api.post("/v1/application/stop")
    @partial(
        idempotent,
        before=stop_without_waiting,
    )
    def application_stop():
        return jsonify(application_runtime.stop())

    @api.post("/v1/application/restart")
    @idempotent
    def application_restart():
        return jsonify(application_runtime.restart())

    @api.post("/v1/application/launch")
    @idempotent
    def application_launch():
        selected_url = application_runtime.launch_url()
        return jsonify(
            application=application_runtime.snapshot(),
            launch_url=selected_url,
        )

    @api.get("/v1/network")
    def network_status():
        return jsonify(
            application_runtime.network_snapshot(request_host_url=request.host_url.rstrip("/"))
        )

    @api.put("/v1/network/application")
    @idempotent
    def network_application_update():
        payload = ApplicationNetworkRequest.model_validate(request.get_json(silent=False) or {})
        password = (
            payload.owner_password.get_secret_value() if payload.owner_password is not None else ""
        )
        result = application_runtime.update_network(
            payload.exposure,
            owner_password=password,
            replace_owner_password=payload.replace_owner_password,
            restart_if_running=payload.restart_if_running,
            secure_transport=request.is_secure,
            remote_addr=request.remote_addr,
            request_host_url=request.host_url.rstrip("/"),
        )
        return jsonify(result)

    @api.post("/v1/plans")
    @partial(idempotent, lock=planning_lock)
    def plans():
        try:
            payload = PlanRequest.model_validate(request.get_json(silent=False) or {})
        except ValidationError as error:
            issues = error.errors(
                include_url=False,
                include_context=False,
                include_input=False,
            )
            issue = issues[0] if issues else {}
            location = ".".join(str(part) for part in issue.get("loc", ()))
            message = " ".join(str(issue.get("msg") or "Request validation failed.").split())[:800]
            if location:
                message = f"{location}: {message}"
            raise ManagerError(
                "validation_error",
                message[:1_000],
                http_status=400,
            ) from error
        try:
            plan = application.plan(
                kind=payload.kind,
                desired=payload.desired,
                expected_revision=payload.expected_revision,
                interface_language=_accepted_language(request.headers.get("Accept-Language")),
            )
        except PlannerValidationError as error:
            raise ManagerError(
                "validation_error",
                str(error)[:2_000],
                http_status=400,
            ) from error
        return jsonify(plan.model_dump(mode="json")), 201

    @api.route("/v1/releases", methods=["GET"])
    def releases():
        current = {}
        for product in ("pandrator", "pandrator-manager"):
            selected = application.store.accepted_release(product)
            if selected is not None:
                current[product] = {
                    key: value for key, value in selected.items() if key != "envelope"
                }
        return jsonify(
            items=application.store.release_slots(),
            current=current,
        )

    @api.get("/v1/releases/manager-update")
    def manager_update():
        return jsonify(application.manager_update())

    @api.post("/v1/releases/plans")
    @partial(idempotent, lock=planning_lock)
    def release_plans():
        payload = ReleasePlanRequest.model_validate(request.get_json(silent=False) or {})
        plan = application.release_plan(
            payload.manifest,
            expected_revision=payload.expected_revision,
            offline=payload.offline,
        )
        return jsonify(plan.model_dump(mode="json")), 201

    @api.post("/v1/uninstall/plans")
    @partial(idempotent, lock=planning_lock)
    def uninstall_plans():
        payload = UninstallPlanRequest.model_validate(request.get_json(silent=False) or {})
        plan = application.uninstall_plan(
            expected_revision=payload.expected_revision,
            purge_data=payload.purge_data,
            export_data=payload.export_data,
        )
        return jsonify(plan.model_dump(mode="json")), 201

    @api.route("/v1/operations", methods=["GET", "POST"])
    @idempotent
    def operations():
        if request.method == "GET":
            return jsonify(
                items=[
                    application.operation_for_reading(operation)
                    for operation in application.store.list_operations()
                ]
            )
        payload = OperationRequest.model_validate(request.get_json(silent=False) or {})
        idempotency_key = request.headers["Idempotency-Key"].strip()
        refuse_uninstalling_by_clients(application.store.get_plan(payload.plan_id))
        operation, created = application.submit_operation(
            plan_id=payload.plan_id,
            plan_digest=payload.plan_digest,
            accepted_confirmations=payload.accepted_confirmations,
            idempotency_key=idempotency_key,
        )
        return (
            jsonify(operation.model_dump(mode="json")),
            202 if created else 200,
        )

    @api.get("/v1/operations/<operation_id>")
    def operation(operation_id: str):
        return jsonify(application.store.get_operation(operation_id).model_dump(mode="json"))

    @api.get("/v1/operations/<operation_id>/tasks")
    def operation_tasks(operation_id: str):
        # Resolve the operation first so an unknown ID has the same typed 404
        # behavior as the record endpoint.
        application.store.get_operation(operation_id)
        return jsonify(
            items=[
                task.model_dump(mode="json")
                for task in application.store.operation_tasks(operation_id)
            ]
        )

    @api.get("/v1/operations/<operation_id>/speech-check.wav")
    def operation_speech_check(operation_id: str):
        operation = application.store.get_operation(operation_id)
        from ..operations.service_tasks import speech_check_file

        path = speech_check_file(application.context.layout, operation.id)
        if not path.is_file():
            raise NotFoundError(
                "The test sentence has no recording.",
                {"operation_id": operation.id},
            )
        return send_file(
            path,
            mimetype="audio/wav",
            max_age=0,
            conditional=True,
        )

    @api.post("/v1/operations/<operation_id>/retry")
    @partial(idempotent, lock=planning_lock)
    def retry_operation(operation_id: str):
        refuse_uninstalling_by_clients(
            application.store.get_plan(application.store.get_operation(operation_id).plan_id)
        )
        try:
            plan = application.retry_plan(operation_id)
        except PlannerValidationError as error:
            raise ManagerError("validation_error", str(error)[:2_000], http_status=400) from error
        return jsonify(plan.model_dump(mode="json")), 201

    @api.post("/v1/operations/<operation_id>/finish-undo")
    @partial(idempotent, lock=planning_lock)
    def finish_undoing_operation(operation_id: str):
        return jsonify(application.finish_undo(operation_id).model_dump(mode="json")), 202

    @api.post("/v1/operations/<operation_id>/cancel")
    @partial(idempotent, lock=ending_lock)
    def cancel_operation(operation_id: str):
        application.store.request_cancellation(operation_id)
        application.context.event_sink.emit(
            "operation.cancel_requested",
            {"operation_id": operation_id},
            operation_id=operation_id,
        )
        return jsonify(status="cancellation_requested", operation_id=operation_id)

    @api.get("/v1/activity")
    def activity():
        try:
            limit = max(1, min(int(request.args.get("limit", "50")), 200))
        except ValueError:
            return jsonify(error={"code": "invalid_activity_limit"}), 400
        return jsonify(
            items=[
                event.model_dump(mode="json")
                for event in application.store.recent_events(limit=limit)
            ]
        )

    @api.get("/v1/logs")
    def logs():
        service_id = request.args.get("service_id", "")
        known = {service.id for service in supervisor.snapshot(wait_seconds=READ_WAIT_SECONDS)}
        if service_id not in known:
            raise NotFoundError(
                "Managed service was not found.",
                {"service_id": service_id},
            )
        try:
            maximum = max(
                1024,
                min(int(request.args.get("bytes", "65536")), 1024 * 1024),
            )
        except ValueError:
            return jsonify(error={"code": "invalid_log_limit"}), 400
        path = application.context.layout.logs / "services" / f"{service_id}.log"
        return jsonify(service_id=service_id, tail=_tail(path, maximum))

    @lifecycle_guard("runtime")
    def runtime_action(action: str):
        payload = RuntimeRequest.model_validate(request.get_json(silent=True) or {})
        snapshot = supervisor.snapshot()
        known_service_ids = {service.id for service in snapshot}
        # A component's name means all of its services.
        services_of: dict[str, list[str]] = {}
        for service in snapshot:
            services_of.setdefault(service.component_id, []).append(service.id)
        requested: list[str] = []
        unknown_service_ids: list[str] = []
        for name in payload.service_ids:
            if name in known_service_ids:
                requested.append(name)
            elif name in services_of:
                requested.extend(services_of[name])
            else:
                unknown_service_ids.append(name)
        if unknown_service_ids:
            raise NotFoundError(
                f"Unknown service or component name: {', '.join(unknown_service_ids)}.",
                {
                    "unknown_service_ids": unknown_service_ids,
                    "known_service_ids": sorted(known_service_ids),
                    "known_component_ids": sorted(services_of),
                },
            )
        requested = list(dict.fromkeys(requested))
        selected = tuple(requested) or tuple(service.id for service in snapshot)
        interrupts = action in {"stop", "restart"} and {
            PANDRATOR_API_SERVICE,
            *PANDRATOR_WORKER_SERVICES,
        }.intersection(selected)
        with (
            application_runtime.work.paused(goes_on=action == "restart")
            if interrupts
            else nullcontext()
        ):
            return perform_runtime_action(action, selected)

    def perform_runtime_action(action: str, selected: tuple[str, ...]):
        stopped: list[str] = []
        if action in {"start", "restart"} and {
            PANDRATOR_API_SERVICE,
            PANDRATOR_MCP_SERVICE,
            *PANDRATOR_WORKER_SERVICES,
        }.intersection(selected):
            # The daemon registers a conservative fallback before a first
            # Pandrator installation exists. Recompose that launch contract
            # after activation so the generic runtime API, CLI, and MCP paths
            # use the active slot's locked Pixi environment just like the
            # guided application-start endpoint does.
            application_runtime.ensure_application_installed()
            if action == "restart":
                stopped = application_runtime.stop_launched_from_old_configuration(selected)
            application_runtime.refresh_specs()
        results = []

        def relaunchable(service_id: str) -> bool:
            # After a restart's refresh, a Pandrator service the current
            # launch no longer registers (MCP unsupported, fewer workers)
            # stays stopped instead of failing the remaining actions.
            return (
                service_id not in PANDRATOR_SERVICE_STOP_ORDER
                or supervisor.spec(service_id) is not None
            )

        # After the restart's coordinated stop every Pandrator service is
        # down, so each is only started: the selection's order cannot stop
        # one again after a dependent started it.
        planned = [
            *(
                (
                    service_id,
                    "start" if stopped and service_id in PANDRATOR_SERVICE_STOP_ORDER else action,
                )
                for service_id in selected
                if action != "restart" or relaunchable(service_id)
            ),
            *(
                (service_id, "start")
                for service_id in stopped
                if service_id not in selected and relaunchable(service_id)
            ),
        ]
        for service_id, service_action in planned:
            application.context.event_sink.emit(
                "runtime.action_requested",
                {"action": service_action, "service_id": service_id},
                service_id=service_id,
            )
            try:
                service = (
                    supervisor.stop(service_id)
                    if service_action == "stop"
                    else application_runtime.start_directly(service_id, service_action)
                )
            except KeyError:
                application.context.event_sink.emit(
                    "runtime.action_failed",
                    {
                        "action": service_action,
                        "service_id": service_id,
                        "error": "Managed service was not found.",
                    },
                    service_id=service_id,
                )
                raise NotFoundError(
                    "Managed service was not found.",
                    {"service_id": service_id},
                ) from None
            except RuntimeError as error:
                application.context.event_sink.emit(
                    "runtime.action_failed",
                    {
                        "action": service_action,
                        "service_id": service_id,
                        "error": str(error),
                    },
                    service_id=service_id,
                )
                details: dict[str, object] = {
                    "service_id": service_id,
                    "action": service_action,
                }
                if stopped:
                    # Name what the restart stopped and could not bring back,
                    # so a retry knows to start them; a service the current
                    # launch no longer registers cannot be started and is left
                    # out.
                    running = {
                        item.id for item in supervisor.snapshot() if item.process is not None
                    }
                    details["left_stopped"] = [
                        item for item in stopped if item not in running and relaunchable(item)
                    ]
                raise ManagerError(
                    "runtime_action_failed",
                    str(error) or "The managed service action failed.",
                    details,
                    409,
                ) from error
            results.append(service)
            application.context.event_sink.emit(
                "runtime.action_completed",
                {"action": service_action, "service_id": service_id},
                component_id=service.component_id,
                service_id=service_id,
            )
        return jsonify(items=application_runtime.service_entries(results))

    @api.post("/v1/runtime/start")
    @idempotent
    def runtime_start():
        return runtime_action("start")

    def end_requested_starts() -> None:
        selected = RuntimeRequest.model_validate(request.get_json(silent=True) or {}).service_ids
        if concerns_pandrator(selected):
            application_runtime.work.hurry()
        services = application.store.list_services()
        known = {
            *(service.id for service in services),
            *(service.component_id for service in services),
            *supervisor.starting_names(),
        }
        # One unknown name refuses the whole request, so it must end nothing.
        if set(selected) <= known:
            if not selected or PANDRATOR_MCP_SERVICE in selected:
                application_runtime.leave_mcp_stopped()
            supervisor.request_stop(selected)

    @api.post("/v1/runtime/stop")
    @partial(idempotent, before=end_requested_starts)
    def runtime_stop():
        return runtime_action("stop")

    @api.post("/v1/runtime/restart")
    @idempotent
    def runtime_restart():
        return runtime_action("restart")

    def busy_manager() -> ManagerError:
        return ManagerError(
            "maintenance_in_progress",
            "The Manager is still working and was not stopped.",
            http_status=409,
        )

    @api.post("/v1/runtime/stop-manager")
    @partial(idempotent, lock=ending_lock)
    def stop_manager():
        if shutdown_callback is None:
            return jsonify(error={"code": "unsupported"}), 501
        only_when_idle = (request.get_json(silent=True) or {}).get("only_when_idle")
        if only_when_idle is not True:
            shutdown_callback()
            return jsonify(status="manager_stopping")
        # Operations are accepted under this lock, so none can begin in between;
        # whoever holds it for longer is starting a program.
        if not mutation_lock.acquire(timeout=5):
            raise busy_manager()
        try:
            if application.store.list_operations(active_only=True, limit=1):
                raise busy_manager()
            shutdown_callback()
        finally:
            mutation_lock.release()
        return jsonify(status="manager_stopping")

    @api.post("/v1/recovery-sessions")
    @partial(idempotent, lock=planning_lock)
    def recovery_session():
        token = sessions.mint_launch_token()
        base_url = (
            selected_manager_exposure.browser_base_url
            if selected_manager_exposure.remote_enabled
            else request.host_url.rstrip("/")
        )
        return jsonify(
            url=f"{base_url}/recovery#token={token}",
            expires_in=sessions.token_ttl_seconds,
        )

    @api.post("/v1/recovery/exchange")
    def recovery_exchange():
        payload = RecoveryExchangeRequest.model_validate(request.get_json(silent=False) or {})
        previous_session, _scoped = request_session()
        session = sessions.exchange(
            payload.token,
            remember=payload.remember,
            user_agent=request.headers.get("User-Agent", ""),
        )
        if session is None:
            return jsonify(error={"code": "invalid_or_expired_token"}), 401
        if previous_session is not None:
            sessions.revoke(previous_session.session_id)
        response = make_response(jsonify(session_payload(session)))
        set_session_cookie(response, session)
        return response

    @api.get("/v1/session")
    def current_browser_session():
        selected = getattr(g, "recovery_session", None)
        if selected is None:
            return jsonify(error={"code": "browser_session_required"}), 401
        return jsonify(session_payload(selected))

    @api.delete("/v1/session")
    def sign_out_browser_session():
        selected = getattr(g, "recovery_session", None)
        if selected is None:
            return jsonify(error={"code": "browser_session_required"}), 401
        revoked = sessions.revoke(selected.session_id)
        response = make_response(jsonify(revoked=revoked))
        clear_session_cookie(response)
        return response

    @api.get("/v1/browser-sessions")
    def list_browser_sessions():
        selected = getattr(g, "recovery_session", None)
        if selected is None:
            return jsonify(error={"code": "browser_session_required"}), 401
        return jsonify(items=sessions.sessions(selected.session_id))

    @api.delete("/v1/browser-sessions")
    def forget_browser_sessions():
        selected = getattr(g, "recovery_session", None)
        if selected is None:
            return jsonify(error={"code": "browser_session_required"}), 401
        revoked = sessions.revoke_all()
        response = make_response(jsonify(revoked=revoked))
        clear_session_cookie(response)
        return response

    @api.get("/recovery")
    @api.get("/recovery/")
    def recovery_index():
        return send_from_directory(recovery_static, "index.html")

    @api.get("/recovery/<path:asset>")
    def recovery_asset(asset: str):
        return send_from_directory(recovery_static, asset)

    return api
