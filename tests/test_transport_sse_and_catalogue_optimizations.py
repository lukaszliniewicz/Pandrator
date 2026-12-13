"""Boundary regression tests for HTTP gzip, provider HTTP pooling, SSE broadcaster, and lazy audio.cpp metadata."""

from __future__ import annotations

import copy
import gc
import gzip
import json
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import requests

from pandrator.logic import (
    audio_cpp_inventory_data,
    elevenlabs_catalogue_http,
    kobold_qwen_http,
    rvc_handler,
    silero_catalogue_http,
    xtts_catalogue_http,
)
from pandrator.web.api import create_app
from pandrator.web.work import WorkService
from pandrator_manager.components import catalog as manager_catalog

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_app(tmp_path: Path):
    app = create_app(data_root=tmp_path / "data", testing=True, background_maintenance=False)
    auth = app.extensions["pandrator"]["auth"]
    auth.initialize_owner("transport-test-password")
    _, token = auth.create_api_token(
        "transport-test",
        scopes=("app.read", "app.write", "app.run", "app.admin"),
    )
    return app, {"Authorization": f"Bearer {token}"}


def _json_response(payload: object, *, status_code: int = 200) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response._content = json.dumps(payload).encode("utf-8")
    response.headers["Content-Type"] = "application/json"
    return response


# ---------------------------------------------------------------------------
# R14: HTTP gzip compression
# ---------------------------------------------------------------------------


def test_http_gzip_compresses_eligible_json_and_weakens_etag(tmp_path: Path):
    app, headers = _make_app(tmp_path)
    try:
        client = app.test_client()

        # Large JSON API response (>= 512 bytes) without ETag: /api/v1/openapi.json
        plain = client.get("/api/v1/openapi.json")
        assert plain.status_code == 200
        assert len(plain.data) >= 512
        assert "Content-Encoding" not in plain.headers
        assert "Accept-Encoding" in plain.vary

        compressed = client.get(
            "/api/v1/openapi.json",
            headers={"Accept-Encoding": "gzip, deflate"},
        )
        assert compressed.status_code == 200
        assert compressed.headers.get("Content-Encoding") == "gzip"
        assert "Accept-Encoding" in compressed.vary
        assert len(compressed.data) < len(plain.data)
        assert gzip.decompress(compressed.data) == plain.data

        # Large JSON API response with strong ETag: /api/v1/services/tts
        tts_plain = client.get("/api/v1/services/tts", headers=headers)
        assert tts_plain.status_code == 200
        assert len(tts_plain.data) >= 512
        plain_etag = tts_plain.headers.get("ETag")
        assert plain_etag is not None and not plain_etag.startswith("W/")

        tts_gzip = client.get(
            "/api/v1/services/tts",
            headers={**headers, "Accept-Encoding": "gzip"},
        )
        assert tts_gzip.status_code == 200
        assert tts_gzip.headers.get("Content-Encoding") == "gzip"
        assert "Accept-Encoding" in tts_gzip.vary
        assert gzip.decompress(tts_gzip.data) == tts_plain.data
        gzip_etag = tts_gzip.headers.get("ETag")
        assert gzip_etag is not None and gzip_etag.startswith("W/")
    finally:
        app.extensions["pandrator"]["services"].close()


def test_http_gzip_compresses_static_js_direct_passthrough_and_preserves_304(tmp_path: Path):
    app, _headers = _make_app(tmp_path)
    try:
        static_app_dir = Path(app.static_folder or "") / "_app"
        js_asset = next(
            (
                path
                for path in sorted(static_app_dir.rglob("*.js"))
                if path.stat().st_size >= 1024
            ),
            None,
        )
        assert js_asset is not None, "Expected a built JS asset >= 1024 bytes under static/_app"
        rel_url = "/_app/" + js_asset.relative_to(static_app_dir).as_posix()
        disk_bytes = js_asset.read_bytes()

        client = app.test_client()
        compressed = client.get(rel_url, headers={"Accept-Encoding": "gzip"})
        assert compressed.status_code == 200
        assert compressed.headers.get("Content-Encoding") == "gzip"
        assert "Accept-Encoding" in compressed.vary
        assert "Accept-Ranges" not in compressed.headers
        assert gzip.decompress(compressed.data) == disk_bytes
        etag = compressed.headers.get("ETag")
        assert etag is not None and etag.startswith("W/")

        # Conditional follow-up with the weakened ETag must return 304 without gzip body.
        not_modified = client.get(
            rel_url,
            headers={"Accept-Encoding": "gzip", "If-None-Match": etag},
        )
        assert not_modified.status_code == 304
        assert "Content-Encoding" not in not_modified.headers
        assert "Accept-Encoding" in not_modified.vary

        # Static HTML (/) and CSS (/_app/.../*.css) are also compressed via direct_passthrough.
        html_disk = (Path(app.static_folder or "") / "index.html").read_bytes()
        assert len(html_disk) >= 512, "Expected built index.html >= 512 bytes"
        html_resp = client.get("/", headers={"Accept-Encoding": "gzip"})
        assert html_resp.status_code == 200
        assert html_resp.headers.get("Content-Encoding") == "gzip"
        assert "Accept-Encoding" in html_resp.vary
        assert gzip.decompress(html_resp.data) == html_disk

        css_asset = next(
            (
                path
                for path in sorted(static_app_dir.rglob("*.css"))
                if path.stat().st_size >= 512
            ),
            None,
        )
        assert css_asset is not None, "Expected a built CSS asset >= 512 bytes under static/_app"
        css_url = "/_app/" + css_asset.relative_to(static_app_dir).as_posix()
        css_resp = client.get(css_url, headers={"Accept-Encoding": "gzip"})
        assert css_resp.status_code == 200
        assert css_resp.headers.get("Content-Encoding") == "gzip"
        assert "Accept-Encoding" in css_resp.vary
        assert gzip.decompress(css_resp.data) == css_asset.read_bytes()
    finally:
        app.extensions["pandrator"]["services"].close()


@pytest.mark.parametrize(
    "accept_encoding",
    [
        None,
        "identity",
        "deflate, br",
        "gzip;q=0",
        "gzip;q=0.0, *;q=1",
        "*;q=0",
    ],
)
def test_http_gzip_skips_when_accept_encoding_disallows_gzip(
    tmp_path: Path, accept_encoding: str | None
):
    app, _headers = _make_app(tmp_path)
    try:
        client = app.test_client()
        req_headers = {"Accept-Encoding": accept_encoding} if accept_encoding is not None else {}
        response = client.get("/api/v1/openapi.json", headers=req_headers)
        assert response.status_code == 200
        assert "Content-Encoding" not in response.headers
        assert "Accept-Encoding" in response.vary
    finally:
        app.extensions["pandrator"]["services"].close()


def test_http_gzip_skips_small_head_range_sse_binary_and_artifact_content(tmp_path: Path):
    from flask import Response as FlaskResponse

    app, headers = _make_app(tmp_path)

    @app.get("/_test_gzip_preencoded")
    def _preencoded():
        resp = FlaskResponse("x" * 1024, mimetype="text/plain")
        resp.headers["Content-Encoding"] = "br"
        return resp

    @app.get("/_test_gzip_mime/<path:mime>")
    def _mime(mime: str):
        return FlaskResponse("<doc>" + ("a" * 1024) + "</doc>", mimetype=mime)

    @app.get("/_test_gzip_streamed")
    def _streamed():
        def chunks():
            yield b"streamed chunk " * 64

        return FlaskResponse(chunks(), mimetype="text/plain")

    try:
        client = app.test_client()
        gzip_headers = {**headers, "Accept-Encoding": "gzip"}

        # Below 512 bytes (/api/v1/health)
        small = client.get("/api/v1/health", headers={"Accept-Encoding": "gzip"})
        assert small.status_code == 200
        assert len(small.data) < 512
        assert "Content-Encoding" not in small.headers

        # HEAD request on large JSON endpoint
        head = client.head("/api/v1/openapi.json", headers={"Accept-Encoding": "gzip"})
        assert head.status_code == 200
        assert "Content-Encoding" not in head.headers

        # Range request (>= 512B so the 512B threshold cannot mask the Range/206 skip)
        static_app_dir = Path(app.static_folder or "") / "_app"
        js_asset = next(
            path for path in sorted(static_app_dir.rglob("*.js")) if path.stat().st_size >= 2048
        )
        rel_url = "/_app/" + js_asset.relative_to(static_app_dir).as_posix()
        ranged = client.get(
            rel_url,
            headers={"Accept-Encoding": "gzip", "Range": "bytes=0-600"},
        )
        assert ranged.status_code == 206
        assert len(ranged.data) >= 512
        assert "Content-Encoding" not in ranged.headers

        # Binary media (/pandrator-logo.png)
        logo = client.get("/pandrator-logo.png", headers={"Accept-Encoding": "gzip"})
        assert logo.status_code == 200
        assert "Content-Encoding" not in logo.headers

        # SSE stream (text/event-stream)
        sse = client.get("/api/v1/events", headers=gzip_headers, buffered=False)
        try:
            assert sse.status_code == 200
            assert "Content-Encoding" not in sse.headers
            chunk = next(sse.response).decode()
            assert chunk == ": heartbeat\n\n"
        finally:
            sse.close()

        # /api/v1/artifacts/<id>/content even for compressible text >= 512 bytes
        artifacts = app.extensions["pandrator"]["artifacts"]
        sessions = app.extensions["pandrator"]["sessions"]
        session_record = sessions.create("Gzip Artifact Skip")
        text_file = app.extensions["pandrator"]["paths"].temporary / "large.txt"
        text_file.parent.mkdir(parents=True, exist_ok=True)
        payload_text = "compressible artifact content " * 100
        text_file.write_text(payload_text, encoding="utf-8")
        artifact = artifacts.register(
            text_file,
            kind="txt",
            role="source_text",
            session_id=session_record.id,
        )
        content_resp = client.get(
            f"/api/v1/artifacts/{artifact.id}/content",
            headers=gzip_headers,
        )
        assert content_resp.status_code == 200
        assert "Content-Encoding" not in content_resp.headers
        assert content_resp.data == payload_text.encode("utf-8")

        # Auth/credential endpoints stay uncompressed (BREACH protection, even before Vary).
        auth_status = client.get("/api/v1/auth/status", headers=gzip_headers)
        assert auth_status.status_code == 200
        assert "Content-Encoding" not in auth_status.headers
        assert "Accept-Encoding" not in auth_status.vary

        # Non-SSE generator-streamed text response >= 512B stays uncompressed.
        streamed = client.get("/_test_gzip_streamed", headers={"Accept-Encoding": "gzip"})
        assert streamed.status_code == 200
        assert len(streamed.data) >= 512
        assert "Content-Encoding" not in streamed.headers

        # Pre-set Content-Encoding is never double-compressed, and application/javascript,
        # image/svg+xml, and application/xml >= 512 bytes are compressed.
        pre = client.get("/_test_gzip_preencoded", headers={"Accept-Encoding": "gzip"})
        assert pre.status_code == 200
        assert pre.headers.get("Content-Encoding") == "br"
        assert pre.data == b"x" * 1024

        for mime in ("application/javascript", "image/svg+xml", "application/xml"):
            resp = client.get(f"/_test_gzip_mime/{mime}", headers={"Accept-Encoding": "gzip"})
            assert resp.status_code == 200
            assert resp.headers.get("Content-Encoding") == "gzip"
            assert "Accept-Encoding" in resp.vary
            assert gzip.decompress(resp.data) == b"<doc>" + (b"a" * 1024) + b"</doc>"

        # Strict-If-Match knowledge PATCH keeps strong ETag uncompressed for follow-up PATCH.
        created = client.post(
            f"/api/v1/sessions/{session_record.id}/knowledge/glossary",
            headers=gzip_headers,
            json={"source_language": "en", "target_language": "de"},
        )
        assert created.status_code in {200, 201}, created.get_json()
        ledger = created.get_json()
        large_entries = [
            {"source": f"term-{idx}", "target": f"Begriff-{idx}-" + ("x" * 40), "locked": True}
            for idx in range(20)
        ]
        patched = client.patch(
            f"/api/v1/knowledge/{ledger['id']}",
            headers={**gzip_headers, "If-Match": f'"{ledger["revision"]}"'},
            json={"payload": {"entries": large_entries, "conflicts": []}},
        )
        assert patched.status_code == 200, patched.get_json()
        assert len(patched.data) >= 512
        assert "Content-Encoding" not in patched.headers
        assert patched.headers["ETag"].startswith('"')
        patched_again = client.patch(
            f"/api/v1/knowledge/{ledger['id']}",
            headers={**gzip_headers, "If-Match": patched.headers["ETag"]},
            json={"payload": {"entries": large_entries, "conflicts": []}},
        )
        assert patched_again.status_code == 200, patched_again.get_json()
    finally:
        app.extensions["pandrator"]["services"].close()


# ---------------------------------------------------------------------------
# R15: Provider HTTP session pooling
# ---------------------------------------------------------------------------


def test_provider_http_modules_reuse_pooled_sessions(monkeypatch: pytest.MonkeyPatch):
    seen: list[tuple[int, str, str]] = []

    def fake_request(self: requests.Session, method: str, url: str, **kwargs):
        seen.append((id(self), method.upper(), url))
        if url.endswith("/health"):
            return _json_response({"ready": True, "status": "ok", "kobold_online": True})
        if url.endswith("/readyz"):
            return _json_response({"ok": True})
        if url.endswith("/v1/models"):
            if "elevenlabs" in url:
                return _json_response([{"model_id": "eleven_v3", "name": "Eleven v3"}])
            if "silero" in url:
                return _json_response({"data": [{"id": "v4_ru"}]})
            return _json_response({"models": ["m1"], "data": [{"id": "xtts-v2"}]})
        if url.endswith("/v2/voices"):
            return _json_response({"voices": [{"voice_id": "v1"}], "has_more": False})
        if url.endswith("/v1/audio/voices"):
            return _json_response({"data": [{"id": "aidar"}], "voices": ["v1"]})
        if url.endswith("/v1/files"):
            return _json_response({"data": []})
        return _json_response({})

    monkeypatch.setattr(requests.Session, "request", fake_request)

    def forbidden_bare(*_args, **_kwargs):
        raise AssertionError("Bare requests.<verb> must not be called; use pooled Session.")

    monkeypatch.setattr(requests, "get", forbidden_bare)
    monkeypatch.setattr(requests, "post", forbidden_bare)
    monkeypatch.setattr(requests, "delete", forbidden_bare)

    # 1. kobold_qwen_http
    seen.clear()
    assert kobold_qwen_http._kobold_qwen_is_ready(
        "http://127.0.0.1:8042", resolve_api_key=lambda: ""
    )
    assert kobold_qwen_http.check_kobold_qwen_connection(
        "http://127.0.0.1:8042",
        resolve_api_key=lambda: "",
        voice_catalog_urls=lambda base: [f"{base}/v1/audio/voices"],
        dedupe_ordered=lambda items: list(dict.fromkeys(items)),
    )
    assert len(seen) == 2
    assert len({session_id for session_id, _, _ in seen}) == 1

    # 2. rvc_handler
    seen.clear()
    assert rvc_handler.is_rvc_available() is True
    assert rvc_handler.get_rvc_models("") == ["m1"]
    assert len(seen) == 2
    assert len({session_id for session_id, _, _ in seen}) == 1

    # 3. elevenlabs_catalogue_http
    seen.clear()
    models = elevenlabs_catalogue_http.get_elevenlabs_model_catalog(
        "https://api.elevenlabs.test",
        normalize_base_url=lambda u: u.rstrip("/"),
        auth_headers=lambda _k: {},
        catalog_status=lambda _e: 0,
        error_factory=lambda: lambda op, code=0, *, incomplete=False: RuntimeError(op),
    )
    voices = elevenlabs_catalogue_http.get_elevenlabs_voice_catalog(
        "https://api.elevenlabs.test",
        normalize_base_url=lambda u: u.rstrip("/"),
        auth_headers=lambda _k: {},
        catalog_status=lambda _e: 0,
        error_factory=lambda: lambda op, code=0, *, incomplete=False: RuntimeError(op),
    )
    assert models and voices
    assert len(seen) == 2
    assert len({session_id for session_id, _, _ in seen}) == 1

    # 4. xtts_catalogue_http
    seen.clear()
    xtts_catalogue_http.get_xtts_models(
        "http://127.0.0.1:8020",
        _openai_models_urls=lambda base: [f"{base}/v1/models"],
        _openai_auth_headers=lambda: {},
        _should_try_next_openai_candidate=lambda code: code == 404,
        _extract_models_from_openai_payload=lambda payload: ["xtts-v2"],
        default_model=lambda: "xtts-v2",
        _merge_catalog_with_discovered=lambda base, disc: list(dict.fromkeys([*base, *disc])),
    )
    xtts_catalogue_http.get_xtts_speakers(
        "http://127.0.0.1:8020",
        _openai_voice_catalog_urls=lambda base: [f"{base}/v1/audio/voices"],
        _openai_auth_headers=lambda: {},
        _should_try_next_openai_candidate=lambda code: code == 404,
        _extract_voices_from_openai_payload=lambda _payload: ["v1"],
        _openai_files_urls=lambda base: [f"{base}/v1/files"],
        _extract_file_ids_from_openai_payload=lambda _payload, *, allowed_purposes: [],
        discoverable_file_purposes=lambda: ("tts_voice",),
        _dedupe_ordered=lambda items: list(dict.fromkeys(str(i) for i in items)),
    )
    assert len(seen) >= 2
    assert len({session_id for session_id, _, _ in seen}) == 1

    # 5. silero_catalogue_http
    seen.clear()
    silero_catalogue_http.get_silero_model_catalog(
        "http://silero.local:8001",
        _normalize_base_url=lambda u, _d: u.rstrip("/"),
        default_base_url=lambda: "http://silero.local:8001",
    )
    silero_catalogue_http.get_silero_voice_catalog(
        "http://silero.local:8001",
        _normalize_base_url=lambda u, _d: u.rstrip("/"),
        default_base_url=lambda: "http://silero.local:8001",
        normalize_silero_language_code=lambda v: str(v or ""),
    )
    assert len(seen) == 2
    assert len({session_id for session_id, _, _ in seen}) == 1


def test_service_routes_reuses_pooled_session_and_closes_on_service_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    app, headers = _make_app(tmp_path)
    services = app.extensions["pandrator"]["services"]
    seen_sessions: list[requests.Session] = []
    closed_session_ids: list[int] = []

    original_close = requests.Session.close

    def tracked_close(self: requests.Session) -> None:
        closed_session_ids.append(id(self))
        original_close(self)

    def fake_request(self: requests.Session, method: str, url: str, **kwargs):
        seen_sessions.append(self)
        if url.endswith("/health"):
            return _json_response({"version": "2.0", "status": "ok"})
        return _json_response(
            {
                "object": "list",
                "data": [
                    {
                        "id": "xtts-v2",
                        "object": "model",
                        "owned_by": "local",
                        "is_default": True,
                        "is_local": True,
                        "removable": False,
                        "source": "builtin",
                        "bundle_complete": True,
                    }
                ],
            }
        )

    monkeypatch.setattr(requests.Session, "request", fake_request)
    monkeypatch.setattr(requests.Session, "close", tracked_close)
    monkeypatch.setattr(
        services.tts_catalogue,
        "snapshot",
        lambda **_kwargs: (
            {
                "services": [
                    {
                        "id": "xtts",
                        "provider": "xtts",
                        "api_base": "http://127.0.0.1:8020",
                        "selected": True,
                        "enabled": True,
                    }
                ]
            },
            "rev-1",
        ),
    )

    try:
        client = app.test_client()
        first = client.get("/api/v1/services/tts/xtts/models", headers=headers)
        second = client.get("/api/v1/services/tts/xtts/models", headers=headers)
        assert first.status_code == 200
        assert second.status_code == 200
        assert len(seen_sessions) == 4
        assert len({id(session) for session in seen_sessions}) == 1
        pooled_id = id(seen_sessions[0])
    finally:
        services.close()

    assert pooled_id in closed_session_ids


def test_thread_local_session_pool_isolates_threads_cookies_and_closes_cross_thread(
    monkeypatch: pytest.MonkeyPatch,
):
    from pandrator.logic.http_session_pool import ThreadLocalSessionPool

    pool = ThreadLocalSessionPool()
    closed_ids: list[int] = []
    original_close = requests.Session.close

    def tracked_close(self: requests.Session) -> None:
        closed_ids.append(id(self))
        original_close(self)

    monkeypatch.setattr(requests.Session, "close", tracked_close)

    worker_sessions: list[tuple[int, int]] = []
    ready = threading.Barrier(3)
    allow_exit = threading.Event()
    reacquired: list[int] = []

    def worker() -> None:
        first = pool.session()
        second = pool.session()
        worker_sessions.append((id(first), id(second)))
        ready.wait(timeout=2.0)
        assert allow_exit.wait(timeout=2.0)
        reacquired.append(id(pool.session()))

    t1 = threading.Thread(target=worker, daemon=True)
    t2 = threading.Thread(target=worker, daemon=True)
    t1.start()
    t2.start()
    ready.wait(timeout=2.0)

    assert len(worker_sessions) == 2
    assert worker_sessions[0][0] == worker_sessions[0][1]
    assert worker_sessions[1][0] == worker_sessions[1][1]
    assert worker_sessions[0][0] != worker_sessions[1][0]

    # Verify cookie policy rejects Set-Cookie storage across callers.
    main_session = pool.session()
    from urllib3.response import HTTPResponse

    raw_response = HTTPResponse(
        body=b"{}",
        headers={"Set-Cookie": "session_id=secret-workspace-a; Path=/"},
        status=200,
        preload_content=False,
    )
    req = requests.Request("GET", "https://provider.example/v1/models").prepare()
    requests.cookies.extract_cookies_to_jar(main_session.cookies, req, raw_response)
    assert len(main_session.cookies) == 0

    # Cross-thread close() must close worker threads' sessions and force fresh sessions after.
    first_ids = {worker_sessions[0][0], worker_sessions[1][0], id(main_session)}
    pool.close()
    assert first_ids <= set(closed_ids)
    allow_exit.set()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)
    assert len(reacquired) == 2
    assert not (set(reacquired) & first_ids)
    pool.close()

    # Exiting worker thread closes its pooled session via weakref finalizer without pool.close().
    ephemeral_pool = ThreadLocalSessionPool()
    ephemeral_ids: list[int] = []

    def ephemeral_worker() -> None:
        ephemeral_ids.append(id(ephemeral_pool.session()))

    ephemeral = threading.Thread(target=ephemeral_worker, daemon=True)
    ephemeral.start()
    ephemeral.join(timeout=2.0)
    del ephemeral
    gc.collect()
    assert ephemeral_ids and ephemeral_ids[0] in closed_ids
    ephemeral_pool.close()


# ---------------------------------------------------------------------------
# R15: Shared SSE broadcaster hub
# ---------------------------------------------------------------------------


def test_sse_broadcaster_shares_single_poll_loop_and_wakes_immediately_post_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    app, headers = _make_app(tmp_path)
    services = app.extensions["pandrator"]["services"]
    broadcaster = app.extensions["pandrator"]["event_broadcaster"]
    assert not broadcaster.running  # Lazy start: no background thread before first subscriber

    # Start with a short poll interval to measure shared O(1) polling across 3 idle tabs.
    broadcaster.poll_interval = 0.05

    bounds_calls = 0
    bounds_threads: list[str] = []
    events_after_calls = 0
    original_bounds = WorkService.event_bounds_in_session
    original_events_after = WorkService.events_after_in_session

    def counted_bounds(db_session):
        nonlocal bounds_calls
        bounds_calls += 1
        bounds_threads.append(threading.current_thread().name)
        return original_bounds(db_session)

    def counted_events_after(self, db_session, context, cursor, *, limit=250):
        nonlocal events_after_calls
        events_after_calls += 1
        return original_events_after(self, db_session, context, cursor, limit=limit)

    monkeypatch.setattr(WorkService, "event_bounds_in_session", staticmethod(counted_bounds))
    monkeypatch.setattr(WorkService, "events_after_in_session", counted_events_after)

    try:
        # Open 3 concurrent idle subscribers
        responses = [
            app.test_client().get("/api/v1/events", headers=headers, buffered=False)
            for _ in range(3)
        ]
        try:
            for resp in responses:
                assert resp.status_code == 200
                assert next(resp.response).decode() == ": heartbeat\n\n"
            assert broadcaster.running
            # Initial connects checked bounds once each, zero events_after while caught up.
            assert events_after_calls == 0

            # Actively consume 3 idle SSE streams across a periodic heartbeat while
            # verifying shared O(1) polling and zero per-tab events_after_in_session calls.
            idle_heartbeats: list[str] = []

            def read_idle_heartbeat(resp) -> None:
                idle_heartbeats.append(next(resp.response).decode())

            bounds_before_idle = bounds_calls
            bounds_threads.clear()
            idle_threads = [
                threading.Thread(target=read_idle_heartbeat, args=(resp,), daemon=True)
                for resp in responses
            ]
            for thread in idle_threads:
                thread.start()
            for thread in idle_threads:
                thread.join(timeout=3.0)
                assert not thread.is_alive(), "Idle subscriber did not emit periodic heartbeat"
            assert idle_heartbeats == [": heartbeat\n\n"] * 3
            idle_polls = bounds_calls - bounds_before_idle
            # All idle bounds queries come strictly from the single shared broadcaster thread
            # (zero per-tab SQLite polling or events_after_in_session queries while idle).
            assert idle_polls >= 2
            assert bounds_threads and set(bounds_threads) == {"pandrator-sse-broadcaster"}
            assert events_after_calls == 0

            # Switch to a long poll interval so wakeup must come from post-commit notify().
            broadcaster.poll_interval = 10.0
            # Let any in-flight 0.05s sleep finish so the next sleep uses 10.0s.
            time.sleep(0.08)

            # Rolled-back in-process JobEvent must NOT wake waiting subscribers.
            received: list[tuple[int, str, float]] = []
            start = time.monotonic()

            def read_next(index: int, resp) -> None:
                chunk = next(resp.response).decode()
                received.append((index, chunk, time.monotonic() - start))

            readers = [
                threading.Thread(target=read_next, args=(idx, resp), daemon=True)
                for idx, resp in enumerate(responses)
            ]
            for thread in readers:
                thread.start()
            time.sleep(0.05)

            with pytest.raises(RuntimeError, match="rollback probe"):
                with services.database.immediate_session() as db_session:
                    services.jobs.enqueue_in_session(db_session, "noop")
                    raise RuntimeError("rollback probe")
            time.sleep(0.1)
            assert received == [], "Rolled-back transaction must not wake SSE subscribers"

            start = time.monotonic()
            services.jobs.enqueue("noop")
            for thread in readers:
                thread.join(timeout=2.0)
                assert not thread.is_alive(), "SSE subscriber did not wake immediately post-commit"

            assert len(received) == 3
            for _idx, chunk, elapsed in received:
                assert "event: job.queued" in chunk
                assert elapsed < 1.5
        finally:
            for resp in responses:
                resp.close()

        # Once all subscribers disconnect, the poller thread exits and stops querying SQLite.
        broadcaster.poll_interval = 0.05
        deadline = time.monotonic() + 1.5
        while broadcaster.running and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not broadcaster.running
        bounds_after_disconnect = bounds_calls
        time.sleep(0.15)
        assert bounds_calls == bounds_after_disconnect
    finally:
        services.close()
    assert not broadcaster.running


def test_sse_broadcaster_detects_external_sqlite_commits_and_stops_on_close(tmp_path: Path):
    app, headers = _make_app(tmp_path)
    services = app.extensions["pandrator"]["services"]
    broadcaster = app.extensions["pandrator"]["event_broadcaster"]
    broadcaster.poll_interval = 0.05

    job = services.jobs.enqueue("noop")
    after_cursor = services.jobs.event_bounds()["latest"]

    resp = app.test_client().get(
        f"/api/v1/events?after={after_cursor}",
        headers=headers,
        buffered=False,
    )
    try:
        assert resp.status_code == 200
        assert next(resp.response).decode() == ": heartbeat\n\n"

        # Simulate an external pandrator-web worker committing directly to SQLite.
        external_chunks: list[str] = []

        def read_external() -> None:
            external_chunks.append(next(resp.response).decode())

        reader = threading.Thread(target=read_external, daemon=True)
        reader.start()
        time.sleep(0.05)

        conn = sqlite3.connect(str(services.paths.database))
        try:
            conn.execute(
                "INSERT INTO job_events (job_id, event_type, payload_json, created_at) "
                "VALUES (?, ?, ?, datetime('now'))",
                (job.id, "job.progress", json.dumps({"progress": 0.5, "status": "running"})),
            )
            conn.commit()
        finally:
            conn.close()

        reader.join(timeout=2.0)
        assert not reader.is_alive()
        assert external_chunks and "event: job.progress" in external_chunks[0]

        # Now prove ApplicationServices.close() wakes a waiting subscriber promptly.
        closed_done = threading.Event()

        def drain_until_close() -> None:
            for _chunk in resp.response:
                pass
            closed_done.set()

        closer = threading.Thread(target=drain_until_close, daemon=True)
        closer.start()
        time.sleep(0.05)
        services.close()
        assert closed_done.wait(timeout=2.0), "Waiting SSE stream did not exit on services.close()"
        closer.join(timeout=2.0)
    finally:
        resp.close()
        services.close()


def test_sse_broadcaster_preserves_access_denied_stream_reset_and_log_suppression(tmp_path: Path):
    app, headers = _make_app(tmp_path)
    services = app.extensions["pandrator"]["services"]
    broadcaster = app.extensions["pandrator"]["event_broadcaster"]
    broadcaster.poll_interval = 0.05

    try:
        # 1. job.log suppression -> stream.cursor without leaking log text
        job = services.jobs.enqueue("noop")
        after_cursor = services.jobs.event_bounds()["latest"]
        resp = app.test_client().get(
            f"/api/v1/events?after={after_cursor}",
            headers=headers,
            buffered=False,
        )
        try:
            assert next(resp.response).decode() == ": heartbeat\n\n"
            chunks: list[str] = []
            reader = threading.Thread(
                target=lambda: chunks.append(next(resp.response).decode()), daemon=True
            )
            reader.start()
            time.sleep(0.05)
            services.jobs.log(job.id, "INFO", "secret-worker-log-line")
            reader.join(timeout=2.0)
            assert not reader.is_alive()
            assert chunks and "event: stream.cursor" in chunks[0]
            assert "secret-worker-log-line" not in chunks[0]
        finally:
            resp.close()

        # 2. cursor expiration while open -> stream.reset
        services.jobs.enqueue("noop")
        stale_cursor = services.jobs.event_bounds()["latest"]
        resp_reset = app.test_client().get(
            f"/api/v1/events?after={stale_cursor}",
            headers=headers,
            buffered=False,
        )
        try:
            assert next(resp_reset.response).decode() == ": heartbeat\n\n"
            reset_chunks: list[str] = []
            reader = threading.Thread(
                target=lambda: reset_chunks.append(next(resp_reset.response).decode()),
                daemon=True,
            )
            reader.start()
            time.sleep(0.05)
            conn = sqlite3.connect(str(services.paths.database))
            try:
                conn.execute(
                    "INSERT INTO job_events (job_id, event_type, payload_json, created_at) "
                    "VALUES (?, ?, ?, datetime('now'))",
                    (job.id, "job.progress", json.dumps({"progress": 0.2})),
                )
                conn.execute(
                    "INSERT INTO job_events (job_id, event_type, payload_json, created_at) "
                    "VALUES (?, ?, ?, datetime('now'))",
                    (job.id, "job.progress", json.dumps({"progress": 0.4})),
                )
                conn.execute("DELETE FROM job_events WHERE id <= ?", (stale_cursor + 1,))
                conn.commit()
            finally:
                conn.close()
            reader.join(timeout=2.0)
            assert not reader.is_alive()
            assert reset_chunks and "event: stream.reset" in reset_chunks[0]
            assert '"reason": "cursor_expired"' in reset_chunks[0]
        finally:
            resp_reset.close()

        # 3. AccessDenied on revoked token disconnects cleanly when woken
        token_record, revocable_token = services.auth.create_api_token(
            "revocable-sse",
            scopes=("app.read",),
        )
        resp_revoked = app.test_client().get(
            "/api/v1/events",
            headers={"Authorization": f"Bearer {revocable_token}"},
            buffered=False,
        )
        try:
            assert next(resp_revoked.response).decode() == ": heartbeat\n\n"
            revoked_chunks: list[str] = []
            reader = threading.Thread(
                target=lambda: revoked_chunks.extend(chunk.decode() for chunk in resp_revoked.response),
                daemon=True,
            )
            reader.start()
            time.sleep(0.05)
            services.auth.revoke_token(token_record.id)
            services.jobs.enqueue("noop")
            reader.join(timeout=2.0)
            assert not reader.is_alive(), "Revoked subscriber did not disconnect on wakeup"
            assert not any("job.queued" in chunk for chunk in revoked_chunks)
        finally:
            resp_revoked.close()

        # 4. Concurrent multi-subscriber job_visibility_clause isolation on shared broadcaster
        from pandrator.web.accounts.credential_resources import default_personal_resources
        from pandrator.web.accounts.installation_mode import INSTALLATION_POLICY_KEY
        from pandrator.web.models import AppSetting

        alice_created = app.test_client().post(
            "/api/v1/admin/users",
            headers={**headers, "Idempotency-Key": "create-sse-alice"},
            json={"login_name": "sse_alice", "display_name": "SSE Alice", "role": "user"},
        )
        assert alice_created.status_code == 201, alice_created.get_json()
        alice_payload = alice_created.get_json()
        alice_user_id = alice_payload["user_id"]
        alice_auth_rev = alice_payload["auth_revision"]
        owner_account = services.auth.initial_account()

        with services.database.immediate_session() as db_session:
            db_session.add(
                AppSetting(
                    key=INSTALLATION_POLICY_KEY,
                    value_json={"schema_version": 1, "mode": "collaboration"},
                    revision=1,
                )
            )
            alice_resources = default_personal_resources(db_session, alice_user_id)
            _alice_token_rec, alice_token = services.auth.create_api_token_in_session(
                db_session,
                "alice-sse",
                scopes=("app.read",),
                user_id=alice_user_id,
                auth_revision=alice_auth_rev,
                resource_grants=alice_resources,
            )
            owner_resources = default_personal_resources(db_session, owner_account.user_id)
            _owner_token_rec, owner_scoped_token = services.auth.create_api_token_in_session(
                db_session,
                "owner-sse",
                scopes=("app.read", "app.write"),
                user_id=owner_account.user_id,
                auth_revision=owner_account.auth_revision,
                resource_grants=owner_resources,
            )

        owner_headers = {"Authorization": f"Bearer {owner_scoped_token}"}
        alice_headers = {"Authorization": f"Bearer {alice_token}"}
        owner_session = app.test_client().post(
            "/api/v1/sessions",
            headers={**owner_headers, "Idempotency-Key": "create-owner-sse-session"},
            json={"name": "Owner Private SSE Session"},
        )
        assert owner_session.status_code == 201, owner_session.get_json()
        owner_session_id = owner_session.get_json()["id"]

        owner_stream = app.test_client().get("/api/v1/events", headers=owner_headers, buffered=False)
        alice_stream = app.test_client().get("/api/v1/events", headers=alice_headers, buffered=False)
        try:
            assert next(owner_stream.response).decode() == ": heartbeat\n\n"
            assert next(alice_stream.response).decode() == ": heartbeat\n\n"
            owner_chunks: list[str] = []
            alice_chunks: list[str] = []
            t_owner = threading.Thread(
                target=lambda: owner_chunks.append(next(owner_stream.response).decode()),
                daemon=True,
            )
            t_alice = threading.Thread(
                target=lambda: alice_chunks.append(next(alice_stream.response).decode()),
                daemon=True,
            )
            t_owner.start()
            t_alice.start()
            time.sleep(0.05)

            services.jobs.enqueue("noop", session_id=owner_session_id)
            t_owner.join(timeout=2.0)
            t_alice.join(timeout=2.0)
            assert not t_owner.is_alive() and not t_alice.is_alive()
            assert owner_chunks and "event: job.queued" in owner_chunks[0]
            assert owner_session_id in owner_chunks[0]
            assert alice_chunks and "event: stream.cursor" in alice_chunks[0]
            assert owner_session_id not in alice_chunks[0]
            assert "job.queued" not in alice_chunks[0]
        finally:
            owner_stream.close()
            alice_stream.close()
    finally:
        services.close()


# ---------------------------------------------------------------------------
# R16: Lazy audio.cpp metadata loading and caching
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "module_name",
    [
        "pandrator.logic.audio_cpp_generation_models",
        "pandrator_manager.components.builtin",
        "pandrator_manager.cli",
    ],
)
def test_importing_modules_performs_zero_audio_cpp_json_reads(module_name: str):
    script = f"""
import builtins
import importlib
from pathlib import Path

forbidden = ("audio_cpp_inventory.json", "audio_cpp_model_metadata.json")
orig_open = builtins.open
orig_read_text = Path.read_text
orig_read_bytes = Path.read_bytes

def check_path(target):
    text = str(target)
    for name in forbidden:
        if name in text:
            raise AssertionError(f"Eager JSON read during import of {module_name}: {{text}}")

def guarded_open(file, *args, **kwargs):
    check_path(file)
    return orig_open(file, *args, **kwargs)

def guarded_read_text(self, *args, **kwargs):
    check_path(self)
    return orig_read_text(self, *args, **kwargs)

def guarded_read_bytes(self, *args, **kwargs):
    check_path(self)
    return orig_read_bytes(self, *args, **kwargs)

builtins.open = guarded_open
Path.read_text = guarded_read_text
Path.read_bytes = guarded_read_bytes

importlib.import_module({module_name!r})
"""
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout


def test_manager_presentation_for_audio_cpp_reuses_cached_models(
    monkeypatch: pytest.MonkeyPatch,
):
    from pandrator.logic import audio_cpp_generation_models
    from pandrator_manager import audio_cpp_inventory as manager_inventory
    from pandrator_manager.components import audiocpp as manager_audiocpp

    # Clear caches so we verify single-read reuse for both inventory and metadata.
    manager_catalog._audio_cpp_models.cache_clear()
    manager_inventory.inventory.cache_clear()
    manager_audiocpp._ensure_model_packages_loaded.cache_clear()
    audio_cpp_inventory_data.inventory.cache_clear()
    audio_cpp_generation_models._registry.cache_clear()
    audio_cpp_generation_models.model_ids.cache_clear()

    reads: dict[str, int] = {}
    original_read_text = Path.read_text

    def counted_read_text(self: Path, *args, **kwargs):
        if self.name in {"audio_cpp_model_metadata.json", "audio_cpp_inventory.json"}:
            key = f"{self.parent.name}/{self.name}"
            reads[key] = reads.get(key, 0) + 1
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counted_read_text)

    # Logic generation models reuse audio_cpp_inventory_data.inventory() without re-reading JSON.
    audio_cpp_inventory_data.inventory()
    first_models = audio_cpp_generation_models.all_models()
    second_models = audio_cpp_generation_models.all_models()
    assert first_models == second_models
    assert audio_cpp_generation_models.get_model(audio_cpp_generation_models.DEFAULT_MODEL_ID)
    assert reads.get("logic/audio_cpp_inventory.json") == 1

    # Manager presentation_for("audio_cpp") reads inventory and metadata once and reuses cache.
    first = manager_catalog.presentation_for("audio_cpp")
    second = manager_catalog.presentation_for("audio_cpp")
    assert first.models == second.models
    assert first.models is second.models
    assert reads.get("pandrator_manager/audio_cpp_model_metadata.json") == 1
    assert reads.get("pandrator_manager/audio_cpp_inventory.json") == 1

    # Lazy BUILTIN_COMPONENTS and builtin_registry() compatibility
    from pandrator_manager.components.builtin import BUILTIN_COMPONENTS, builtin_registry

    assert any(component.id == "audio_cpp" for component in BUILTIN_COMPONENTS)
    registry = builtin_registry()
    assert registry.definition("audio_cpp").models == first.models


def test_family_takes_reference_text_avoids_deepcopy_while_family_metadata_isolates(
    monkeypatch: pytest.MonkeyPatch,
):
    # Ensure inventory is loaded
    audio_cpp_inventory_data.inventory()

    deepcopy_calls = 0
    original_deepcopy = copy.deepcopy

    def counted_deepcopy(value, memo=None):
        nonlocal deepcopy_calls
        deepcopy_calls += 1
        return original_deepcopy(value, memo)

    monkeypatch.setattr(audio_cpp_inventory_data.copy, "deepcopy", counted_deepcopy)

    result = audio_cpp_inventory_data.family_takes_reference_text("qwen3_tts")
    assert isinstance(result, bool)
    assert deepcopy_calls == 0

    # family_metadata must still isolate callers from mutating cached inventory.
    meta = audio_cpp_inventory_data.family_metadata("qwen3_tts")
    assert deepcopy_calls >= 1
    assert meta
    meta["id"] = "mutated_in_caller"
    meta_again = audio_cpp_inventory_data.family_metadata("qwen3_tts")
    assert meta_again["id"] == "qwen3_tts"
