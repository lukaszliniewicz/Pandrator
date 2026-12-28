"""Refuse translations whose target repeats the source language."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from pandrator.logic.dubbing.languages import translation_language_conflict
from pandrator.web.api import create_app
from pandrator.web.auth import BootstrapTokenStore
from pandrator.web.models import (
    Job,
    SessionRecord,
    WorkflowExecutionPlan,
)
from tests.web_test_support import prepare_web_test_data_root


@pytest.mark.parametrize(
    ("source", "target", "refused"),
    [
        ("en", "en", True),
        ("en-GB", "en-GB", True),
        ("en-gb", "EN-GB", True),
        ("pt-BR", "pt", True),
        ("en-GB", "en", True),
        ("en", "English", True),
        ("pt", "pt-BR", False),
        ("pt", "pt-PT", False),
        ("pt-BR", "pt-PT", False),
        ("en-GB", "en-US", False),
        ("en-US", "en-GB", False),
        ("zh-Hans", "zh-Hant", False),
        ("zh-Hant", "zh-Hans", False),
        ("en", "fr", False),
        ("auto", "en", False),
        ("auto", "auto", False),
        ("", "en", False),
        ("und", "en", False),
        ("unknown", "en", False),
        ("en-x-us", "en-US", False),
        ("sr-x-latn", "sr-Latn", False),
        ("en", "en-x-plain", False),
        ("en-x-plain", "en", True),
    ],
)
def test_translation_language_rule(source, target, refused):
    message = translation_language_conflict(source, target)
    if refused:
        assert message is not None
        assert "Choose a different target language" in message
    else:
        assert message is None


@pytest.fixture
def client(tmp_path):
    paths = prepare_web_test_data_root(tmp_path)
    bootstrap = BootstrapTokenStore()
    token = bootstrap.issue()
    app = create_app(
        data_root=tmp_path,
        testing=True,
        bootstrap_tokens=bootstrap,
        public_origin="https://pandrator.example",
    )
    test_client = app.test_client()
    csrf = test_client.post(
        "/api/v1/auth/bootstrap", json={"token": token}
    ).get_json()["csrf_token"]
    services = app.extensions["pandrator"]["services"]
    try:
        yield SimpleNamespace(
            client=test_client,
            headers={"X-CSRF-Token": csrf},
            services=services,
            database=services.database,
            paths=paths,
        )
    finally:
        services.database.dispose()


def _session(client, *, source, target):
    created = client.client.post(
        "/api/v1/sessions",
        json={
            "name": "Translation language",
            "workflow_kind": "subtitles",
            "source_language": source,
            "target_language": target,
            "included_stages": ["translate", "export"],
        },
        headers=client.headers,
    )
    assert created.status_code == 201, created.get_json()
    return created.get_json()["id"]


def test_stage_run_refuses_the_same_target_language_before_a_job(client):
    session_id = _session(client, source="en", target="en")
    response = client.client.post(
        f"/api/v1/sessions/{session_id}/stages/translate/run",
        json={},
        headers=client.headers,
    )
    assert response.status_code == 422, response.get_json()
    body = response.get_json()["error"]
    assert body["code"] == "validation_error"
    assert "Choose a different target language" in body["message"]
    with client.database.session() as db:
        assert db.scalar(select(func.count()).select_from(Job)) == 0


def test_workflow_plan_refuses_the_same_target_language_before_a_job(client):
    session_id = _session(client, source="pt-BR", target="pt")
    response = client.client.post(
        f"/api/v1/sessions/{session_id}/workflow-plans",
        json={"target_stage": "translate"},
        headers=client.headers,
    )
    assert response.status_code == 422, response.get_json()
    body = response.get_json()["error"]
    assert body["code"] == "validation_error"
    assert "Choose a different target language" in body["message"]
    with client.database.session() as db:
        assert db.scalar(select(func.count()).select_from(Job)) == 0
        assert (
            db.scalar(select(func.count()).select_from(WorkflowExecutionPlan)) == 0
        )


def test_a_plan_judges_the_target_language_of_this_run(client):
    session_id = _session(client, source="en", target="en")
    _upload_captions(client, session_id, "en")
    response = client.client.post(
        f"/api/v1/sessions/{session_id}/workflow-plans",
        json={"target_stage": "translate", "overrides": {"target_language": "fr"}},
        headers=client.headers,
    )
    assert response.status_code == 201, response.get_json()


def test_generation_with_a_missing_translation_is_refused_before_a_job(client):
    created = client.client.post(
        "/api/v1/sessions",
        json={
            "name": "Dub into the same language",
            "workflow_kind": "voiceover",
            "source_language": "en",
            "target_language": "en",
            "included_stages": ["translate", "generate_audio", "export"],
        },
        headers=client.headers,
    )
    session_id = created.get_json()["id"]
    _upload_captions(client, session_id, "en")
    response = client.client.post(
        f"/api/v1/sessions/{session_id}/stages/generate_audio/run",
        json={},
        headers=client.headers,
    )
    assert response.status_code == 422, response.get_json()
    assert "Choose a different target language" in response.get_json()["error"]["message"]
    with client.database.session() as db:
        assert db.scalar(select(func.count()).select_from(Job)) == 0


def _upload_captions(client, session_id, language):
    with client.database.session() as db:
        record = db.get(SessionRecord, session_id)
        directory = client.paths.sessions / record.storage_key
    directory.mkdir(parents=True, exist_ok=True)
    source_path = directory / "source.srt"
    source_path.write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nOlá.\n", encoding="utf-8"
    )
    client.services.artifacts.register(
        source_path,
        kind="srt",
        role="upload",
        session_id=session_id,
        metadata={"original_filename": "source.srt", "language": language},
    )


def test_regional_variant_target_is_allowed_in_the_workflow(client):
    session_id = _session(client, source="pt", target="pt-BR")
    _upload_captions(client, session_id, "pt")
    response = client.client.post(
        f"/api/v1/sessions/{session_id}/stages/translate/run",
        json={},
        headers=client.headers,
    )
    assert response.status_code == 202, response.get_json()
    with client.database.session() as db:
        job = db.scalar(select(Job))
        assert job is not None and job.kind == "dubbing.translate"
