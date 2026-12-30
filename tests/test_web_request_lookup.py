"""A keyed write whose answer was lost can be looked up by the one who sent it."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import requests
from sqlalchemy import select

from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.db.models import ApiIdempotency, utcnow
from pandrator_mcp.clients.application import ApplicationClient
from pandrator_mcp.credentials import CredentialResolver
from pandrator_mcp.errors import PandratorMcpError
from pandrator_mcp.network_policy import NetworkPolicy, TargetMode
from pandrator_mcp.targets import TargetProfile, TargetRegistry
from tests.web_test_support import prepare_web_test_data_root

KEY = "lookup-session-create-1"


@pytest.fixture
def web(tmp_path: Path):
    prepare_web_test_data_root(tmp_path)
    tokens = BootstrapTokenStore()
    app = create_app(data_root=tmp_path, testing=True, bootstrap_tokens=tokens)
    client = app.test_client()
    bootstrap = client.post("/api/v1/auth/bootstrap", json={"token": tokens.issue()})
    headers = {"X-CSRF-Token": bootstrap.get_json()["csrf_token"]}
    services = app.extensions["pandrator"]["services"]
    yield app, services, client, headers
    services.database.dispose()


def _create(client, headers, key: str = KEY):
    return client.post(
        "/api/v1/sessions",
        json={"name": "Lookup", "workflow_kind": "audiobook"},
        headers={**headers, "Idempotency-Key": key},
    )


def _record(services, key: str = KEY) -> str:
    with services.database.snapshot_session() as session:
        return session.scalar(
            select(ApiIdempotency.id).where(ApiIdempotency.idempotency_key == key)
        )


def _change(services, **values: Any) -> None:
    identifier = _record(services)
    with services.database.immediate_session() as session:
        record = session.get_one(ApiIdempotency, identifier)
        for name, value in values.items():
            setattr(record, name, value)


def test_the_sender_learns_the_state_and_nobody_else(web):
    app, services, client, headers = web
    created = _create(client, headers)
    assert created.status_code == 201

    found = client.get(f"/api/v1/requests/{KEY}").get_json()
    assert set(found) == {"key", "state", "created_at", "expires_at"}
    assert (found["key"], found["state"]) == (KEY, "completed")
    assert found["created_at"] < found["expires_at"]
    assert created.get_json()["id"] not in str(found)

    _token, raw = services.auth.create_api_token("Another reader", scopes=("app.read",))
    other = app.test_client().get(
        f"/api/v1/requests/{KEY}", headers={"Authorization": f"Bearer {raw}"}
    )
    assert other.status_code == 200
    assert other.get_json()["state"] == "unknown"
    assert other.get_json()["created_at"] is None
    assert app.test_client().get(f"/api/v1/requests/{KEY}").status_code == 401
    assert client.get("/api/v1/requests/short").status_code == 422


def test_running_stale_expired_and_reused_keys(web):
    _app, services, client, headers = web
    assert client.get(f"/api/v1/requests/{KEY}").get_json()["state"] == "unknown"
    assert _create(client, headers).status_code == 201

    _change(services, state="in_progress", resource_id=None, resource_kind=None)
    assert client.get(f"/api/v1/requests/{KEY}").get_json()["state"] == "running"
    _change(services, created_at=utcnow() - timedelta(hours=1))
    assert client.get(f"/api/v1/requests/{KEY}").get_json()["state"] == "unknown"
    _change(services, state="completed", created_at=utcnow(), expires_at=utcnow())
    assert client.get(f"/api/v1/requests/{KEY}").get_json()["state"] == "unknown"

    # The same key on two operations cannot say which request is meant.
    _change(services, expires_at=utcnow() + timedelta(hours=1))
    with services.database.immediate_session() as session:
        first = session.get_one(ApiIdempotency, _record(services))
        session.add(
            ApiIdempotency(
                principal_subject=first.principal_subject,
                operation_id="someOtherOperation",
                idempotency_key=KEY,
                request_digest="0" * 64,
                state="completed",
                status_code=200,
                response_json={},
                expires_at=first.expires_at,
            )
        )
    assert client.get(f"/api/v1/requests/{KEY}").get_json()["state"] == "unknown"


def test_expired_records_do_not_hide_a_second_live_one(web):
    _app, services, client, headers = web
    assert _create(client, headers).status_code == 201
    with services.database.immediate_session() as session:
        first = session.get_one(ApiIdempotency, _record(services))
        for number in range(12):
            session.add(
                ApiIdempotency(
                    principal_subject=first.principal_subject,
                    operation_id=f"operation{number:02}",
                    idempotency_key=KEY,
                    request_digest="0" * 64,
                    state="completed",
                    status_code=200,
                    response_json={},
                    expires_at=first.expires_at if number == 11 else utcnow() - timedelta(hours=1),
                )
            )
    assert client.get(f"/api/v1/requests/{KEY}").get_json()["state"] == "unknown"


def test_asking_for_an_answer_never_starts_the_work(web):
    _app, services, client, headers = web
    asking = {**headers, "Idempotency-Answer-Only": "1"}
    refused = _create(client, asking)
    assert refused.status_code == 409
    assert refused.get_json()["error"]["code"] == "idempotency_in_progress"
    assert services.sessions.list() == []

    created = _create(client, headers).get_json()
    assert _create(client, asking).get_json()["id"] == created["id"]
    _change(services, expires_at=utcnow() - timedelta(hours=1))
    assert _create(client, asking).status_code == 409
    assert len(services.sessions.list()) == 1


class _LosingSession(requests.Session):
    """Send requests to the Flask application, losing the answer to each write."""

    def __init__(self, app, client, headers) -> None:
        super().__init__()
        self.client = client
        self.csrf = headers
        self.writes = 0

    def get(self, url: str, **kwargs: Any):
        return _Response(self.client.get(urlsplit(url).path, query_string=kwargs.get("params")))

    def request(self, method: str, url: str, **kwargs: Any):
        self.writes += 1
        answer = self.client.open(
            urlsplit(url).path,
            method=method,
            data=kwargs["data"],
            headers={**kwargs["headers"], **self.csrf},
        )
        if self.writes == 1:
            raise requests.exceptions.ReadTimeout("The answer was lost.")
        return _Response(answer)


class _Response:
    def __init__(self, response) -> None:
        self.status_code = response.status_code
        self.body = response.get_data()

    def iter_content(self, chunk_size: int):
        yield self.body

    def close(self) -> None:
        pass


def _application(app, client, headers):
    origin = "http://127.0.0.1:8097"
    registry = TargetRegistry(
        [TargetProfile(name="local", mode=TargetMode.LOCAL_MANAGED, workspace="C:/Pandrator")],
        network_policy=NetworkPolicy(lambda _host, _port: ("127.0.0.1",)),
        local_discovery=lambda _profile: (origin, "manager-id"),
    )
    session = _LosingSession(app, client, headers)
    application = ApplicationClient(
        registry.bind("local"),
        CredentialResolver(()),
        session=session,
        local_bootstrap=lambda _target, _session: headers["X-CSRF-Token"],
    )
    return application, session


def test_a_session_whose_creation_answer_was_lost_is_returned_to_the_assistant(web):
    app, services, client, headers = web
    application, session = _application(app, client, headers)

    result = application._request_json(
        "/api/v1/sessions",
        method="POST",
        body={"name": "Lost answer", "workflow_kind": "audiobook"},
        idempotency_key=KEY,
    )

    assert result["name"] == "Lost answer"
    assert session.writes == 2
    assert [row.id for row in services.sessions.list() if row.name == "Lost answer"] == [
        result["id"]
    ]


def test_a_key_used_again_with_other_arguments_never_gives_the_other_answer(web):
    app, services, client, headers = web
    assert _create(client, headers).status_code == 201
    application, _session = _application(app, client, headers)

    with pytest.raises(PandratorMcpError) as refused:
        application._request_json(
            "/api/v1/sessions",
            method="POST",
            body={"name": "Another", "workflow_kind": "audiobook"},
            idempotency_key=KEY,
        )

    assert refused.value.code == "idempotency_conflict"
    assert [row.name for row in services.sessions.list()] == ["Lookup"]
