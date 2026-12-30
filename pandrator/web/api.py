"""Flask application factory for the browser and API clients."""

from __future__ import annotations

import os
from pathlib import Path

from flask import Flask
from werkzeug.middleware.proxy_fix import ProxyFix

from .accounts.auth import BootstrapTokenStore
from .api_routes import register_routes
from .api_server import MAX_REQUEST_BODY_BYTES
from .application_services import ApplicationServices
from .http.route_context import RouteContext
from .http_compression import register_compression
from .http_lifecycle import (
    ApiGuards,
    frontend_script_policy,
    load_or_create_flask_secret,
)
from .repair.repair_batch_routes import register_repair_batch_routes

# The hosts a loopback request may name when the caller configures none. The
# holding application applies the same rule before the app exists.
DEFAULT_TRUSTED_HOSTS = ["localhost", "127.0.0.1", "[::1]"]


def static_directory() -> Path:
    """The built frontend's folder, which the API and the holding page serve."""

    return Path(__file__).with_name("static")


def create_app(
    *,
    data_root: str | os.PathLike[str] | None = None,
    testing: bool = False,
    trusted_hosts: list[str] | None = None,
    proxy_hops: int = 0,
    secure_cookies: bool = False,
    bootstrap_tokens: BootstrapTokenStore | None = None,
    capability_ttl_seconds: int | None = None,
    background_maintenance: bool | None = None,
    public_origin: str | None = None,
    remote_mode: bool = False,
) -> Flask:
    """Compose the dependency graph, HTTP lifecycle, and domain routes."""

    maintenance_enabled = not testing if background_maintenance is None else background_maintenance
    services = ApplicationServices.build(
        data_root=data_root,
        bootstrap_tokens=bootstrap_tokens,
        capability_ttl_seconds=capability_ttl_seconds,
        public_origin=public_origin,
        remote_mode=remote_mode,
        background_checkpoints=maintenance_enabled,
    )
    try:
        # Repair interrupted job/domain transitions once at startup. Normal API
        # reads stay lock-free; terminal transitions update only their owner.
        services.jobs.reconcile()
        services.running_work.go_on(after_start=True)
        static_dir = static_directory()
        app = Flask(
            __name__,
            static_folder=str(static_dir),
            static_url_path="/assets",
        )
        app.config.update(
            SECRET_KEY=load_or_create_flask_secret(services.paths),
            TESTING=testing,
            MAX_CONTENT_LENGTH=MAX_REQUEST_BODY_BYTES,
            # Cookies are shared across ports on a host. Keep local apps from
            # replacing Pandrator's authenticated session with their own.
            SESSION_COOKIE_NAME="pandrator_session",
            SESSION_COOKIE_HTTPONLY=True,
            SESSION_COOKIE_SAMESITE="Lax",
            SESSION_COOKIE_SECURE=secure_cookies,
            TRUSTED_HOSTS=trusted_hosts or list(DEFAULT_TRUSTED_HOSTS),
            PANDRATOR_PROXY_HOPS=proxy_hops,
        )
        if proxy_hops:
            app.wsgi_app = ProxyFix(
                app.wsgi_app,
                x_for=proxy_hops,
                x_proto=proxy_hops,
                x_host=proxy_hops,
                x_port=proxy_hops,
            )

        app.extensions["pandrator"] = services.extension_mapping()
        from .accounts.security_events import SecurityEventSink

        security_event_sink = SecurityEventSink(os.environ.get("PANDRATOR_SECURITY_LOG"))
        app.extensions["pandrator_security_events"] = security_event_sink
        security_event_sink.announce()
        guards = ApiGuards(
            app,
            services,
            testing=testing,
            script_policy=frontend_script_policy(static_dir),
        )
        register_compression(app)
        guards.register()
        register_routes(
            app,
            RouteContext(
                services=services,
                guards=guards,
                static_dir=static_dir,
            ),
        )

        register_repair_batch_routes(
            app, RouteContext(services=services, guards=guards, static_dir=static_dir)
        )

        if maintenance_enabled:
            services.startup_maintenance.start()
            services.quick_transcriptions.start_maintenance()
        return app
    except BaseException:
        services.close()
        raise
