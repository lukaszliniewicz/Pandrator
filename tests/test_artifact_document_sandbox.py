"""Project files cannot acquire a visiting editor's application-origin authority."""

import io
import sqlite3
import wave
from contextlib import closing

from sqlalchemy import func, select

from pandrator.web.db.models import Artifact, AuditEvent
from tests.test_account_authentication_integration import case as case  # noqa: F401
from tests.test_provider_workspace_access import no_network as no_network  # noqa: F401


def _upload(case, filename, data):
    created = case.client.post(
        "/api/v1/sessions",
        json={"name": "Untrusted document", "workflow_kind": "audiobook"},
        headers={"X-CSRF-Token": case.csrf},
    )
    assert created.status_code == 201
    result = case.client.post(
        "/api/v1/uploads",
        data={
            "session_id": created.get_json()["id"],
            "attach_to_session": "false",
            "file": (io.BytesIO(data), filename),
        },
        headers={"X-CSRF-Token": case.csrf},
    )
    assert result.status_code == 201
    return f"/api/v1/artifacts/{result.get_json()['artifact_id']}/content"


def test_artifact_document_navigation_has_an_opaque_origin_and_no_script_permission(case):
    content = b"<!doctype html><title>Untrusted project document</title>"
    path = _upload(case, "document.html", content)
    for method in ("get", "head"):
        response = getattr(case.client, method)(path)
        assert response.status_code == 200
        policy = response.headers["Content-Security-Policy"]
        sandbox = next(
            part.strip() for part in policy.split(";") if part.strip().startswith("sandbox")
        )
        assert sandbox.split() == ["sandbox", "allow-downloads"]
        assert "private, no-cache" in response.headers["Cache-Control"]
        assert response.mimetype == "text/html"
        assert response.data == (content if method == "get" else b"")
    # Application documents retain their normal script/bootstrap policy.
    assert "sandbox" not in case.client.get("/").headers["Content-Security-Policy"]


def test_immutable_artifact_revalidates_and_checks_access_on_every_request(case):
    content = b"disposable audio payload"
    path = _upload(case, "take.mp3", content)
    first = case.client.get(path)
    assert first.status_code == 200
    assert first.data == content
    etag = first.headers.get("ETag")
    assert etag
    assert first.headers["Cache-Control"] == "private, no-cache"
    second = case.client.get(path, headers={"If-None-Match": etag})
    assert second.status_code == 304
    artifact_id = path.rsplit("/", 2)[1]
    with case.database.immediate_session() as session:
        artifact = session.get(Artifact, artifact_id)
        assert artifact is not None
        artifact.state = "deleted"
    denied = case.client.get(path, headers={"If-None-Match": etag})
    assert denied.status_code == 404


def test_listening_to_single_passages_does_not_fill_the_audit_log(case):
    path = _upload(case, "take.mp3", b"disposable audio payload")

    def read(**headers: str) -> int:
        """How many entries reading the file adds."""
        written = select(func.count(AuditEvent.id)).where(AuditEvent.action == "artifact_content")
        with case.database.snapshot_session() as session:
            before = session.scalar(written) or 0
        response = case.client.get(path, headers=headers)
        assert response.status_code == (304 if headers else 200)
        with case.database.snapshot_session() as session:
            return (session.scalar(written) or 0) - before

    assert read() == 1
    etag = case.client.get(path).headers["ETag"]
    assert read(**{"If-None-Match": etag}) == 0
    with case.database.immediate_session() as session:
        artifact = session.get(Artifact, path.rsplit("/", 2)[1])
        assert artifact is not None
        artifact.role = "generation_take"
    assert read() == 0


def test_read_routes_answer_while_another_connection_holds_the_writer(case):
    path = _upload(case, "take.mp3", b"disposable audio payload")
    artifact_id = path.rsplit("/", 2)[1]
    routes = {
        "/api/v1/admin/users": 200,
        f"/api/v1/artifacts/{artifact_id}/audio-preview": 409,
        f"/api/v1/artifacts/{artifact_id}/waveform": 409,
        path: 200,
    }
    with closing(sqlite3.connect(case.database.path)) as writer, writer:
        writer.execute("BEGIN IMMEDIATE")
        for route, expected in routes.items():
            response = case.client.get(route)
            assert response.status_code == expected, (route, response.status_code, response.data)


def test_only_the_pdf_worker_may_compile_webassembly(case):
    def allows(path):
        return "'wasm-unsafe-eval'" in case.client.get(path).headers["Content-Security-Policy"]

    assert allows("/_app/immutable/assets/pdf.worker.min.CjEcRF4W.mjs?v=1")
    for path in (
        "/",
        "/_app/immutable/chunks/pdf.worker.js",
        "/api/v1/artifacts/pdf.worker.mjs/content",
        "/sessions/x/_app/immutable/assets/pdf.worker.mjs",
    ):
        assert not allows(path), path


def test_artifact_sandbox_preserves_audio_ranges_and_bytes(case):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(8000)
        output.writeframes(b"\0\0" * 8000)
    content = buffer.getvalue()
    path = _upload(case, "sound.wav", content)
    response = case.client.get(path, headers={"Range": "bytes=0-15"})
    assert response.status_code == 206
    assert response.data == content[:16]
    assert response.headers["Content-Range"] == f"bytes 0-15/{len(content)}"
    assert "sandbox allow-downloads" in response.headers["Content-Security-Policy"]
