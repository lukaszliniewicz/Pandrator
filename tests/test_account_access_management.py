"""Seeing and withdrawing connections, changing one's password, signing somebody out."""

from __future__ import annotations

import logging
import re
import sqlite3
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from authlib.oauth2.rfc7636 import create_s256_code_challenge
from flask.testing import FlaskClient
from sqlalchemy import select

from pandrator.web.accounts.actor_models import JobActorRecord
from pandrator.web.accounts.auth_models import UserCredential
from pandrator.web.accounts.models import Workspace
from pandrator.web.accounts.security_events import SecurityEventSink
from pandrator.web.db import models as m
from tests.test_account_authentication_integration import case as case  # noqa: F401
from tests.test_collaboration_authentication import PASSWORD, enable, new_account

NEW_PASSWORD = "another made up password for this test"
WRONG_PASSWORD = "a made up password that is not the one"
REDIRECT = "http://127.0.0.1:43123/callback"


def sign_in(case, login="alice", password=PASSWORD):
    client = case.app.test_client()
    response = client.post("/api/v1/auth/login", json={"login_name": login, "password": password})
    assert response.status_code == 200, response.get_json()
    return client, {"X-CSRF-Token": response.get_json()["csrf_token"]}


def status(client):
    return client.get("/api/v1/auth/status").get_json()


def enrol(client: FlaskClient, *, exchange: bool = True):
    """Approve an assistant in a signed-in browser, and let it take its token."""
    client_id, verifier = str(uuid4()), "v" * 64
    asked = client.get(
        "/api/v1/auth/automation/authorize",
        query_string={
            "response_type": "code",
            "client_id": client_id,
            "client_name": "Test assistant",
            "redirect_uri": REDIRECT,
            "scope": "app.read app.write",
            "state": "made-up-state",
            "code_challenge": create_s256_code_challenge(verifier),
            "code_challenge_method": "S256",
        },
    )
    nonce = re.search(r'name="authorization_nonce" value="([^"]+)"', asked.get_data(as_text=True))
    assert nonce is not None, asked.get_data(as_text=True)
    approved = client.post(
        "/api/v1/auth/automation/authorize",
        data={"authorization_nonce": nonce.group(1), "decision": "approve"},
    )
    assert approved.status_code == 302, approved.get_data(as_text=True)
    form = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "code": parse_qs(urlsplit(approved.headers["Location"]).query)["code"][0],
        "code_verifier": verifier,
    }
    if not exchange:
        return client_id, form
    answer = client.application.test_client().post("/api/v1/auth/automation/token", data=form)
    assert answer.status_code == 200, answer.get_json()
    return client_id, {"Authorization": f"Bearer {answer.get_json()['access_token']}"}


def make_token(client, headers, label="Script"):
    answer = client.post(
        "/api/v1/auth/tokens",
        json={"label": label, "scopes": ["app.read", "app.write", "app.credentials.read"]},
        headers=headers,
    )
    assert answer.status_code == 201, answer.get_json()
    return answer.get_json()["id"], {"Authorization": f"Bearer {answer.get_json()['token']}"}


def bearer_works(case, headers) -> bool:
    code = case.app.test_client().get("/api/v1/sessions", headers=headers).status_code
    assert code in {200, 401}, code
    return code == 200


def change(client, headers, current=PASSWORD, new=NEW_PASSWORD, **extra):
    return client.post(
        "/api/v1/auth/password",
        json={"current_password": current, "new_password": new, **extra},
        headers=headers,
    )


def share(case, owner, headers):
    """A project of the signed-in person's, and a link to it."""
    made = owner.post(
        "/api/v1/sessions",
        json={"name": "Shared"},
        headers={**headers, "Idempotency-Key": uuid4().hex},
    ).get_json()
    with case.database.snapshot_session() as session:
        project_id = session.get(m.SessionRecord, made["id"]).project_id
    sharing = owner.get("/api/v1/admin/public-sharing").get_json()
    if not sharing.get("enabled"):
        enabled = owner.put(
            "/api/v1/admin/public-sharing",
            json={"enabled": True, "public_origin": "http://localhost", "expected_revision": 0},
            headers=headers,
        )
        assert enabled.status_code == 200, enabled.get_json()
    answer = owner.post(
        f"/api/v1/projects/{project_id}/links",
        json={
            "label": "A guest",
            "mode": "manage_project",
            "expires_in_days": 1,
            "request_key": str(uuid4()),
        },
        headers=headers,
    )
    assert answer.status_code in {200, 201}, answer.get_json()
    return answer.get_json()


def visit(case, link):
    """A new visitor who opens the link."""
    visitor = case.app.test_client()
    opened = visitor.post(
        f"/api/v1/public-links/{link['link']['id']}/redeem",
        json={"token": parse_qs(urlsplit(link["url"]).fragment)["token"][0]},
        headers={"Origin": "http://localhost"},
    )
    return visitor, opened


def queue_job(case, client, headers, status="queued") -> str:
    """A job of the signed-in person's, as their browser would have asked for it."""
    with client.session_transaction() as cookie:
        raw = cookie["auth_session"]
    captured = case.auth.browser_sessions.resolve(raw)
    with case.database.immediate_session() as session:
        workspace_id = session.scalar(
            select(Workspace.id).where(Workspace.personal_owner_user_id == captured.user_id)
        )
        job = m.Job(kind="test.work", status=status, workspace_id=workspace_id)
        session.add(job)
        session.flush()
        session.add(
            JobActorRecord(
                job_id=job.id,
                user_id=captured.user_id,
                auth_revision=captured.auth_revision,
                context_json={},
            )
        )
        return job.id


def user_revision(case, user_id) -> int:
    with case.database.snapshot_session() as session:
        return session.get(UserCredential, user_id).auth_revision


def test_a_user_sees_and_withdraws_only_their_own_connections(case, monkeypatch):
    enable(case, monkeypatch)
    new_account(case)
    new_account(case, "bruno")
    alice, alice_headers = sign_in(case)
    bruno, bruno_headers = sign_in(case, "bruno")
    client_id, assistant = enrol(alice)
    token_id, token = make_token(alice, alice_headers)
    assert bearer_works(case, assistant) and bearer_works(case, token)

    assistants = alice.get("/api/v1/auth/automation-clients").get_json()["items"]
    assert [item["id"] for item in assistants] == [client_id]
    listed = assistants[0]
    assert listed["name"] == "Test assistant" and listed["kind"] == "automation_client"
    assert listed["allowed_scopes"] == ["app.read", "app.write"]
    assert listed["created_at"] and listed["last_used_at"] and listed["expires_at"]
    assert listed["revoked_at"] is None and listed["current"] is False
    tokens = alice.get("/api/v1/auth/tokens").get_json()["items"]
    assert {item["client_id"] for item in tokens} == {client_id, None}
    assert not any(item["current"] for item in tokens)
    own = case.app.test_client().get("/api/v1/auth/tokens", headers=token).get_json()["items"]
    assert [item["id"] for item in own if item["current"]] == [token_id]

    assert bruno.get("/api/v1/auth/automation-clients").get_json()["items"] == []
    assert bruno.get("/api/v1/auth/tokens").get_json()["items"] == []
    for path in (f"automation-clients/{client_id}", f"tokens/{token_id}"):
        assert bruno.delete(f"/api/v1/auth/{path}", headers=bruno_headers).status_code == 404
    assert bearer_works(case, assistant) and bearer_works(case, token)

    gone = alice.delete(f"/api/v1/auth/automation-clients/{client_id}", headers=alice_headers)
    assert gone.status_code == 204
    assert not bearer_works(case, assistant)
    assert alice.get("/api/v1/auth/automation-clients").get_json()["items"][0]["revoked_at"]


def test_a_changed_password_ends_other_browsers_and_keeps_connections(
    case, monkeypatch, tmp_path, caplog
):
    enable(case, monkeypatch)
    account = new_account(case)
    events = tmp_path / "security.jsonl"
    sink = SecurityEventSink(str(events))
    case.app.extensions["pandrator_security_events"] = sink
    first, first_headers = sign_in(case)
    second, _ = sign_in(case)
    _client_id, assistant = enrol(first)
    _token_id, token = make_token(first, first_headers)
    _pending_id, unexchanged = enrol(first, exchange=False)
    assert status(first)["can_change_password"] is True
    revision = user_revision(case, account.user_id)
    with first.session_transaction() as cookie:
        old_session = cookie["auth_session"]

    with caplog.at_level(logging.DEBUG):
        refused = change(first, first_headers, current=WRONG_PASSWORD)
        assert refused.status_code == 403
        assert refused.get_json()["error"]["code"] == "current_password_wrong"
        assert change(first, first_headers, new=PASSWORD).status_code == 400
        assert change(first, first_headers, new="too short").status_code == 422
        assert change(first, {}).get_json()["error"]["code"] == "csrf_failed"
        assert user_revision(case, account.user_id) == revision
        changed = change(first, first_headers)
    assert changed.status_code == 200, changed.get_json()
    answer = changed.get_json()
    assert answer["authenticated"] is True and answer["access_withdrawn"] is False
    assert answer["withdrawn_assistants"] == 0 and answer["withdrawn_tokens"] == 0
    assert user_revision(case, account.user_id) == revision + 1

    new_headers = {"X-CSRF-Token": answer["csrf_token"]}
    assert answer["csrf_token"] != first_headers["X-CSRF-Token"]
    with first.session_transaction() as cookie:
        assert cookie["auth_session"] != old_session
    assert case.auth.browser_sessions.resolve(old_session) is None
    assert status(second)["authenticated"] is False
    assert first.post("/api/v1/auth/logout", headers=first_headers).status_code == 403
    make_token(first, new_headers, "After")
    assert bearer_works(case, assistant) and bearer_works(case, token)
    # An approval not yet collected does not survive the change.
    collected = case.app.test_client().post("/api/v1/auth/automation/token", data=unexchanged)
    assert collected.status_code == 400

    login = {"login_name": "alice", "password": PASSWORD}
    assert case.app.test_client().post("/api/v1/auth/login", json=login).status_code == 401
    sign_in(case, password=NEW_PASSWORD)
    assert first.post("/api/v1/auth/logout", headers=new_headers).status_code == 200

    # Windows cannot keep such a file to its owner, so nothing is recorded there.
    recorded = events.read_text() if sink.enabled else ""
    assert ('"event":"password_changed"' in recorded) is sink.enabled
    database = sqlite3.connect(case.database.path)
    try:
        stored = "\n".join(database.iterdump())
    finally:
        database.close()
    assert "auth_password_change" in stored
    for text in (stored, recorded, caplog.text):
        for secret in (PASSWORD, NEW_PASSWORD, WRONG_PASSWORD):
            assert secret not in text


def test_withdrawing_all_access_with_a_new_password(case, monkeypatch):
    enable(case, monkeypatch)
    new_account(case)
    first, headers = sign_in(case)
    _client_id, assistant = enrol(first)
    _token_id, token = make_token(first, headers)
    answer = change(first, headers, withdraw_access=True).get_json()
    assert answer["access_withdrawn"] is True
    assert answer["withdrawn_assistants"] == 1 and answer["withdrawn_tokens"] == 1
    assert answer["withdrawn_links"] == 0
    assert not bearer_works(case, assistant) and not bearer_works(case, token)
    assert status(first)["authenticated"] is True


def test_shared_links_stay_with_a_new_password_unless_all_access_is_withdrawn(case, monkeypatch):
    enable(case, monkeypatch)
    # The initial Administrator, who may also switch sharing on.
    first, headers = sign_in(case, "owner")
    link = share(case, first, headers)
    guest, opened = visit(case, link)
    assert opened.status_code == 200, opened.get_json()
    named = {"X-Pandrator-Project-Link": link["link"]["id"]}
    assert guest.get("/api/v1/auth/status", headers=named).get_json()["authenticated"]

    kept = change(first, headers)
    assert kept.status_code == 200, kept.get_json()
    assert kept.get_json()["withdrawn_links"] == 0
    # The open visit was of the old revision; the link itself still works.
    assert guest.get("/api/v1/auth/status", headers=named).status_code == 401
    assert visit(case, link)[1].status_code == 200

    headers = {"X-CSRF-Token": kept.get_json()["csrf_token"]}
    ended = change(
        first,
        headers,
        current=NEW_PASSWORD,
        new=PASSWORD,
        withdraw_access=True,
    )
    assert ended.status_code == 200, ended.get_json()
    assert ended.get_json()["withdrawn_links"] == 1
    assert visit(case, link)[1].status_code == 403


def test_work_under_way_holds_a_new_password_until_it_is_let_stop(case, monkeypatch):
    enable(case, monkeypatch)
    account = new_account(case)
    new_account(case, "bruno")
    first, headers = sign_in(case)
    second, _ = sign_in(case)
    bruno, bruno_headers = sign_in(case, "bruno")
    queue_job(case, bruno, bruno_headers, "running")
    queue_job(case, first, headers, "succeeded")
    queued = queue_job(case, first, headers)
    revision = user_revision(case, account.user_id)
    with first.session_transaction() as cookie:
        session_before = cookie["auth_session"]

    for _ in range(6):
        held = change(first, headers)
        assert held.status_code == 409, held.get_json()
        assert held.get_json()["error"]["code"] == "work_under_way"
        assert held.get_json()["error"]["details"] == {"jobs": 1}
    assert user_revision(case, account.user_id) == revision
    with first.session_transaction() as cookie:
        assert cookie["auth_session"] == session_before
    assert status(second)["authenticated"] is True
    sign_in(case)

    changed = change(first, headers, stop_work=True)
    assert changed.status_code == 200, changed.get_json()
    assert user_revision(case, account.user_id) == revision + 1
    assert status(second)["authenticated"] is False
    with case.database.snapshot_session() as session:
        assert session.get(m.Job, queued).status == "queued"
    # Another account's running job holds nobody else up.
    again = {"X-CSRF-Token": changed.get_json()["csrf_token"]}
    with case.database.immediate_session() as session:
        session.get(m.Job, queued).status = "failed"
    assert change(first, again, current=NEW_PASSWORD, new=PASSWORD).status_code == 200


def test_wrong_present_passwords_share_the_sign_in_limit(case, monkeypatch):
    enable(case, monkeypatch)
    account = new_account(case)
    client, headers = sign_in(case)
    for _ in range(5):
        assert change(client, headers, current=WRONG_PASSWORD).status_code == 403
    for response in (
        change(client, headers),
        case.app.test_client().post(
            "/api/v1/auth/login",
            json={"login_name": "alice", "password": PASSWORD},
        ),
    ):
        assert response.status_code == 429
        assert response.get_json()["error"]["code"] == "login_throttled"
        assert response.headers["Retry-After"]
    assert status(client)["authenticated"] is True
    assert user_revision(case, account.user_id) == account.auth_revision + 1


def test_tokens_assistants_and_guests_get_no_password_route(case, monkeypatch):
    enable(case, monkeypatch)
    new_account(case)
    owner, headers = sign_in(case, "owner")
    _client_id, assistant = enrol(owner)
    _token_id, token = make_token(owner, headers)
    for bearer in (assistant, token):
        response = change(case.app.test_client(), bearer)
        assert response.status_code == 403
        assert response.get_json()["error"]["code"] == "browser_session_required"
        seen = case.app.test_client().get("/api/v1/auth/status", headers=bearer).get_json()
        assert seen["can_change_password"] is False

    link = share(case, owner, headers)
    visitor, opened = visit(case, link)
    assert opened.status_code == 200, opened.get_json()
    guest = {
        "X-Pandrator-Project-Link": link["link"]["id"],
        "X-CSRF-Token": opened.get_json()["csrf_token"],
    }
    assert change(visitor, guest).status_code == 403
    assert (
        visitor.get("/api/v1/auth/status", headers=guest).get_json()["can_change_password"] is False
    )


def test_an_installation_without_a_password_has_none_to_change(case):
    assert status(case.client)["can_change_password"] is False
    response = change(case.client, {"X-CSRF-Token": case.csrf}, current=WRONG_PASSWORD)
    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "password_not_set"


def test_one_person_with_a_password_changes_it(case):
    case.auth.initialize_owner(PASSWORD)
    # Setting a password on the command line ends the launch sign-in.
    response = case.client.post("/api/v1/auth/login", json={"password": PASSWORD})
    headers = {"X-CSRF-Token": response.get_json()["csrf_token"]}
    assert status(case.client)["can_change_password"] is True
    changed = change(case.client, headers)
    assert changed.status_code == 200, changed.get_json()
    fresh = case.app.test_client()
    assert fresh.post("/api/v1/auth/login", json={"password": PASSWORD}).status_code == 401
    assert fresh.post("/api/v1/auth/login", json={"password": NEW_PASSWORD}).status_code == 200


def test_an_administrator_signs_a_user_out_everywhere(case, monkeypatch):
    enable(case, monkeypatch)
    account = new_account(case)
    admin, admin_headers = sign_in(case, "owner")
    alice, alice_headers = sign_in(case)
    _client_id, assistant = enrol(alice)
    _token_id, token = make_token(alice, alice_headers)
    revision = user_revision(case, account.user_id)
    path = f"/api/v1/admin/users/{account.user_id}/sign-out"

    def sign_out(client, headers, expected=revision, url=path):
        return client.post(url, json={"expected_auth_revision": expected}, headers=headers)

    assert sign_out(alice, alice_headers).status_code == 403
    stale = sign_out(admin, admin_headers, revision + 1)
    assert stale.status_code == 409
    assert stale.get_json()["error"]["code"] == "stale_account"
    owner_id = status(admin)["principal"]["user_id"]
    own = sign_out(
        admin,
        admin_headers,
        user_revision(case, owner_id),
        f"/api/v1/admin/users/{owner_id}/sign-out",
    )
    assert own.status_code == 409 and own.get_json()["error"]["code"] == "own_account"
    assert status(admin)["authenticated"] and status(alice)["authenticated"]

    done = sign_out(admin, admin_headers)
    assert done.status_code == 200, done.get_json()
    assert done.get_json()["auth_revision"] == revision + 1
    assert done.get_json()["is_active"] is True
    assert status(alice)["authenticated"] is False
    assert not bearer_works(case, assistant) and not bearer_works(case, token)
    sign_in(case)
    with case.database.snapshot_session() as session:
        assert (
            session.query(m.AuditEvent)
            .filter_by(
                action="account_users_sign_out", resource_id=account.user_id, status_code=200
            )
            .count()
            == 1
        )
