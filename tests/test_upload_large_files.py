"""Large uploads: what interruptions, a full disk and a second request leave."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
from collections import namedtuple
from datetime import timedelta
from pathlib import Path
from unittest import mock

import pytest

from pandrator.web import api_server
from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.artifacts import uploads
from pandrator.web.artifacts.upload_activity import UploadBusy, upload_activity
from pandrator.web.db import models as m
from tests.test_loopback_proxy_trust import _serving
from tests.test_upload_publication import workspace as workspace  # noqa: F401
from tests.web_test_support import prepare_web_test_data_root

MIB = 1024 * 1024
# Text, since a file that is none is refused; never the same twice.
PAYLOAD = (os.urandom(MIB).hex() + "and a short end.\n").encode()


def start(workspace, payload=PAYLOAD, *, filename="book.txt", session=True, key=None):
    client, headers, session_id, _, _ = workspace
    body = {"filename": filename, "size_bytes": len(payload), "chunk_size": MIB}
    if session:
        body["session_id"] = session_id
    if key:
        headers = {**headers, "Idempotency-Key": key}
    return client.post("/api/v1/uploads/init", json=body, headers=headers)


def put(workspace, upload_id, index, payload=PAYLOAD):
    client, headers, *_ = workspace
    return client.put(
        f"/api/v1/uploads/{upload_id}/chunks/{index}",
        data=payload[index * MIB : (index + 1) * MIB],
        headers={**headers, "Content-Type": "application/octet-stream"},
    )


def send(workspace, payload=PAYLOAD, **kwargs):
    upload_id = start(workspace, payload, **kwargs).get_json()["id"]
    for index in range((len(payload) + MIB - 1) // MIB):
        assert put(workspace, upload_id, index, payload).status_code == 200
    return upload_id


def complete(workspace, upload_id):
    client, headers, *_ = workspace
    return client.post(f"/api/v1/uploads/{upload_id}/complete", headers=headers)


def status(workspace, upload_id):
    return workspace[0].get(f"/api/v1/uploads/{upload_id}").get_json()


def folder(workspace, upload_id) -> Path:
    return workspace[4].temporary / "uploads" / upload_id


def assert_published(workspace, response, payload=PAYLOAD):
    _, _, _, database, paths = workspace
    assert response.status_code == 201, response.get_json()
    result = response.get_json()
    assert result["sha256"] == hashlib.sha256(payload).hexdigest()
    with database.snapshot_session() as unit:
        artifact = unit.get_one(m.Artifact, result["artifact_id"])
    assert paths.managed_path(artifact.relative_path).read_bytes() == payload
    assert not folder(workspace, result["upload_id"]).exists()


def test_join_stopped_by_a_full_disk_goes_on_with_what_it_has(workspace, monkeypatch):
    upload_id = send(workspace)
    calls = []

    def full(_descriptor):
        calls.append(1)
        if len(calls) == 2:
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(uploads.os, "fsync", full)
    response = complete(workspace, upload_id)
    assert response.status_code == 507, response.get_json()
    assert response.get_json()["error"]["code"] == "insufficient_storage"
    # A part goes once its bytes are in the joined file, and not before.
    directory = folder(workspace, upload_id)
    assert sorted(path.name for path in directory.iterdir()) == [
        "00000001.part",
        "00000002.part",
        "assembled.part",
    ]
    monkeypatch.undo()
    assert_published(workspace, complete(workspace, upload_id))


def test_failed_publication_keeps_the_joined_file(workspace, monkeypatch):
    services = workspace[0].application.extensions["pandrator"]
    upload_id = send(workspace)

    def fail(*_args, **_kwargs):
        raise RuntimeError("publication failed")

    monkeypatch.setattr(services["source_library"], "ensure_for_artifact_in_session", fail)
    with pytest.raises(RuntimeError):
        complete(workspace, upload_id)
    assert (folder(workspace, upload_id) / "assembled.part").read_bytes() == PAYLOAD
    assert not list(workspace[4].uploads.glob(f"{upload_id}-*"))
    monkeypatch.undo()
    assert_published(workspace, complete(workspace, upload_id))


def test_completion_interrupted_after_the_file_was_moved_is_found_again(workspace):
    upload_id = send(workspace)
    directory = folder(workspace, upload_id)
    # As a stopped server leaves it: moved to its place, never registered.
    (workspace[4].uploads / f"{upload_id}-book.txt").write_bytes(PAYLOAD)
    for part in directory.glob("*.part"):
        part.unlink()
    assert_published(workspace, complete(workspace, upload_id))


def test_an_upload_an_older_version_left_half_joined_completes(workspace):
    upload_id = send(workspace)
    (folder(workspace, upload_id) / "assembled-0123.part").write_bytes(PAYLOAD[:MIB])
    assert_published(workspace, complete(workspace, upload_id))


def test_lost_chunk_is_asked_for_again(workspace):
    upload_id = send(workspace)
    (folder(workspace, upload_id) / "00000001.part").unlink()
    response = complete(workspace, upload_id)
    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "upload_incomplete"
    assert status(workspace, upload_id)["received"] == [0, 2]
    assert put(workspace, upload_id, 1).status_code == 200
    assert_published(workspace, complete(workspace, upload_id))


@pytest.mark.parametrize("key", [None, "large-upload-1"])
def test_too_little_space_is_said_before_anything_is_sent(workspace, monkeypatch, key):
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(uploads.shutil, "disk_usage", lambda _path: usage(10**12, 0, 10 * MIB))
    response = start(workspace, key=key)
    assert response.status_code == 507, response.get_json()
    error = response.get_json()["error"]
    assert error["code"] == "insufficient_storage"
    assert "only 10 MB is free" in error["message"]
    directory = workspace[4].temporary / "uploads"
    assert not directory.exists() or not list(directory.iterdir())


def test_a_second_request_for_a_busy_upload_is_told_to_wait(workspace):
    client, headers, session_id, _, paths = workspace
    upload_id = send(workspace)
    with upload_activity(paths, session_id=session_id, upload_id=upload_id):
        for response in (
            put(workspace, upload_id, 0),
            complete(workspace, upload_id),
            client.delete(f"/api/v1/uploads/{upload_id}", headers=headers),
            client.post(
                "/api/v1/uploads",
                data={"session_id": session_id, "file": (io.BytesIO(b"text"), "other.txt")},
                headers=headers,
            ),
        ):
            assert response.status_code == 409, response.get_json()
            assert response.get_json()["error"]["code"] == "upload_busy"
            assert response.headers["Retry-After"] == "2"
    assert_published(workspace, complete(workspace, upload_id))


def test_cancel_while_the_parts_are_joined_removes_nothing(workspace, monkeypatch):
    service = workspace[0].application.extensions["pandrator"]["chunk_uploads"]
    upload_id = send(workspace)
    refused = []

    def cancel_now(_descriptor):
        if len(refused) == 3:  # One for each chunk; other writers sync too.
            return
        try:
            service.cancel(upload_id)
        except UploadBusy:
            refused.append(True)

    monkeypatch.setattr(uploads.os, "fsync", cancel_now)
    response = complete(workspace, upload_id)
    assert refused == [True, True, True]
    assert_published(workspace, response)


def test_cancel_removes_a_file_left_between_moving_and_registering(workspace):
    client, headers, *_ = workspace
    upload_id = send(workspace)
    orphan = workspace[4].uploads / f"{upload_id}-book.txt"
    orphan.write_bytes(PAYLOAD)
    assert client.delete(f"/api/v1/uploads/{upload_id}", headers=headers).status_code == 204
    assert not orphan.exists()
    assert not folder(workspace, upload_id).exists()


def test_a_chunk_sent_again_leaves_the_later_joined_ones(workspace, monkeypatch):
    services = workspace[0].application.extensions["pandrator"]
    upload_id = send(workspace)

    def fail(*_args, **_kwargs):
        raise RuntimeError("publication failed")

    monkeypatch.setattr(services["source_library"], "ensure_for_artifact_in_session", fail)
    with pytest.raises(RuntimeError):
        complete(workspace, upload_id)
    monkeypatch.undo()
    # The joined file is the only copy; the first chunk is sent again, changed.
    changed = b"a" * MIB + PAYLOAD[MIB:]
    assert put(workspace, upload_id, 0, changed).status_code == 200
    assert_published(workspace, complete(workspace, upload_id), changed)


def test_a_damaged_chunk_leaves_the_later_joined_ones(workspace):
    upload_id = send(workspace)
    directory = folder(workspace, upload_id)
    (directory / "assembled.part").write_bytes(PAYLOAD)
    (directory / "assembled.part").open("r+b").write(b"spoilt")
    (directory / "00000000.part").write_bytes(b"short")
    for index in (1, 2):
        (directory / f"{index:08d}.part").unlink()
    response = complete(workspace, upload_id)
    assert response.get_json()["error"]["code"] == "upload_incomplete"
    assert status(workspace, upload_id)["received"] == [1, 2]
    assert put(workspace, upload_id, 0).status_code == 200
    assert_published(workspace, complete(workspace, upload_id))


def test_chunks_keep_an_upload_alive_and_old_ones_go_while_the_server_runs(workspace):
    services = workspace[0].application.extensions["pandrator"]
    database = workspace[3]
    upload_id = start(workspace).get_json()["id"]

    def expire(delta):
        with database.immediate_session() as unit:
            unit.get_one(m.UploadSessionRecord, upload_id).expires_at = m.utcnow() + delta

    expire(timedelta(minutes=1))
    assert put(workspace, upload_id, 0).status_code == 200
    with database.snapshot_session() as unit:
        left = unit.get_one(m.UploadSessionRecord, upload_id).expires_at
    assert left.replace(tzinfo=None) > (m.utcnow() + timedelta(hours=23)).replace(tzinfo=None)

    expire(timedelta(minutes=-1))
    maintenance = services["startup_maintenance"]
    maintenance._completed.set()
    with mock.patch.object(maintenance._stop, "wait", side_effect=[False, True]):
        maintenance._periodic_purge()
    assert not folder(workspace, upload_id).exists()


XTTS_FILES = {
    "config.json": b'{"model": "xtts"}',
    "model.pth": PAYLOAD,
    "speakers_xtts.pth": b"speakers",
    "vocab.json": b'{"vocab": []}',
}


def _install(workspace, upload_ids):
    client, headers, *_ = workspace
    catalogue = client.application.extensions["pandrator"]["tts_catalogue"]
    services = [{"id": "xtts", "api_base": "http://127.0.0.1:9", "connection_mode": "external"}]
    sent = []

    def post(_url, data=None, **_kwargs):
        sent.append(b"".join(data))
        answer = mock.Mock(status_code=201)
        answer.json.return_value = {
            "id": "narrator",
            "object": "model",
            "owned_by": "user",
            "bytes": 1,
        }
        return answer

    with (
        mock.patch.object(catalogue, "snapshot", return_value=({"services": services}, 0)),
        mock.patch("pandrator.web.providers.service_routes.requests.post", side_effect=post),
    ):
        response = client.post(
            "/api/v1/services/tts/xtts/models",
            json={"model_id": "narrator", "upload_ids": upload_ids},
            headers=headers,
        )
    return response, sent


def test_xtts_model_is_installed_from_its_four_uploads(workspace):
    ids = [send(workspace, data, filename=name, session=False) for name, data in XTTS_FILES.items()]
    response, sent = _install(workspace, ids)
    assert response.status_code == 201, response.get_json()
    for name, data in XTTS_FILES.items():
        assert f'filename="{name}"'.encode() in sent[0]
        assert b"\r\n\r\n" + data + b"\r\n" in sent[0]
    for upload_id in ids:
        assert status(workspace, upload_id)["state"] == "canceled"
        assert not folder(workspace, upload_id).exists()
    # The files are not kept as sources of anyone's.
    assert workspace[0].get("/api/v1/sources").get_json()["items"] == []


def test_xtts_model_uploads_that_cannot_be_used(workspace):
    ids = [send(workspace, data, filename=name, session=False) for name, data in XTTS_FILES.items()]
    unfinished = start(workspace, filename="model.pth", session=False).get_json()["id"]
    in_project = send(workspace, filename="model.pth")
    for replacement, expected in (
        (unfinished, 409),
        (in_project, 409),
        ("nobody", 404),
        (ids[0], 409),
    ):
        response, sent = _install(workspace, [ids[0], replacement, ids[2], ids[3]])
        assert (response.status_code, sent) == (expected, []), response.get_json()
    response, sent = _install(workspace, [ids[0], ids[0], ids[2], ids[3]])
    assert (response.status_code, sent) == (409, [])
    assert status(workspace, ids[0])["state"] == "open"
    # A part lost from disk is asked for again rather than refused for a day.
    (folder(workspace, ids[1]) / "00000001.part").unlink()
    response, sent = _install(workspace, ids)
    assert (response.status_code, sent) == (409, [])
    assert status(workspace, ids[1])["received"] == [0, 2]


def test_a_shortened_part_is_asked_for_again_before_a_model_is_handed_on(workspace):
    ids = [send(workspace, data, filename=name, session=False) for name, data in XTTS_FILES.items()]
    part = folder(workspace, ids[1]) / "00000001.part"
    part.write_bytes(part.read_bytes()[:-1])
    response, sent = _install(workspace, ids)
    assert (response.status_code, sent) == (409, [])
    assert status(workspace, ids[1])["received"] == [0, 2]


def test_a_given_checksum_is_checked_before_a_model_is_handed_on(workspace):
    client, headers, *_ = workspace
    ids = [send(workspace, data, filename=name, session=False) for name, data in XTTS_FILES.items()]
    database = workspace[3]

    def expect(upload_id, value):
        with database.immediate_session() as unit:
            unit.get_one(m.UploadSessionRecord, upload_id).expected_hash = value

    expect(ids[1], hashlib.sha256(b"something else").hexdigest())
    response, sent = _install(workspace, ids)
    assert (response.status_code, sent) == (409, []), response.get_json()
    assert status(workspace, ids[1])["received"] == []
    for index in range(3):
        assert put(workspace, ids[1], index).status_code == 200
    expect(ids[1], hashlib.sha256(PAYLOAD).hexdigest())
    response, sent = _install(workspace, ids)
    assert response.status_code == 201, response.get_json()
    assert PAYLOAD in sent[0]


def test_bundle_import_names_a_finished_upload(workspace):
    client, headers, *_ = workspace
    route = "/api/v1/session-bundles/import"
    assert client.post(route, json={}, headers=headers).status_code == 422
    upload_id = send(workspace, filename="old.pandrator-session", session=False)
    refused = client.post(route, json={"upload_id": upload_id}, headers=headers)
    assert refused.get_json()["error"]["code"] == "upload_incomplete"
    assert client.post(route, json={"upload_id": "nobody"}, headers=headers).status_code == 404
    result = complete(workspace, upload_id).get_json()
    assert (
        client.post(
            route, json={"upload_id": upload_id, "source_artifact_id": "x"}, headers=headers
        ).status_code
        == 422
    )
    queued = client.post(route, json={"upload_id": upload_id}, headers=headers)
    assert queued.status_code == 202, queued.get_json()
    job = client.application.extensions["pandrator"]["jobs"].get(queued.get_json()["id"])
    assert job.payload_json["source_artifact_id"] == result["artifact_id"]


def test_one_request_is_limited_alike_and_a_larger_bundle_goes_in_chunks(tmp_path, monkeypatch):
    limit = 2 * MIB
    prepare_web_test_data_root(tmp_path)
    tokens = BootstrapTokenStore()
    token = tokens.issue()
    monkeypatch.setattr(api_server, "MAX_REQUEST_BODY_BYTES", limit)
    monkeypatch.setattr("pandrator.web.api.MAX_REQUEST_BODY_BYTES", limit)
    app = create_app(
        data_root=tmp_path, testing=True, bootstrap_tokens=tokens, background_maintenance=False
    )
    assert app.config["MAX_CONTENT_LENGTH"] == limit
    client = app.test_client()
    csrf = client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()["csrf_token"]
    cookie = client.get_cookie("pandrator_session")
    assert cookie is not None
    base = {"Cookie": f"pandrator_session={cookie.value}", "X-CSRF-Token": csrf}
    bundle = os.urandom(3 * MIB)

    def call(port, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        try:
            connection.request(method, path, body=body, headers={**base, **(headers or {})})
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def post_json(port, path, value=None):
        return call(
            port, "POST", path, json.dumps(value or {}), {"Content-Type": "application/json"}
        )

    try:
        with _serving(app, host="127.0.0.1", trust_loopback_proxy=False) as port:
            # Announced only: waitress refuses before it reads a body.
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
            connection.putrequest("POST", "/api/v1/uploads")
            connection.putheader("Content-Length", str(len(bundle)))
            connection.endheaders()
            assert connection.getresponse().status == 413
            connection.close()

            status_code, body = post_json(
                port,
                "/api/v1/uploads/init",
                {
                    "filename": "big.pandrator-session",
                    "size_bytes": len(bundle),
                    "chunk_size": MIB,
                },
            )
            assert status_code == 201, body
            upload_id = json.loads(body)["id"]
            for index in range(3):
                status_code, body = call(
                    port,
                    "PUT",
                    f"/api/v1/uploads/{upload_id}/chunks/{index}",
                    bundle[index * MIB : (index + 1) * MIB],
                    {"Content-Type": "application/octet-stream"},
                )
                assert status_code == 200, body
            status_code, body = post_json(port, f"/api/v1/uploads/{upload_id}/complete")
            assert status_code == 201, body
            status_code, body = post_json(
                port, "/api/v1/session-bundles/import", {"upload_id": upload_id}
            )
            assert status_code == 202, body
    finally:
        app.extensions["pandrator"]["database"].dispose()


def test_waitress_and_flask_accept_the_same_request():
    server = api_server.create_api_server(lambda _environ, _start: [], {}, host="127.0.0.1", port=0)
    try:
        assert server.adj.max_request_body_size == api_server.MAX_REQUEST_BODY_BYTES
    finally:
        server.close()
