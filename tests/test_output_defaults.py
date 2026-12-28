"""What a new project exports, and what of one project may become a default."""

from __future__ import annotations

from uuid import uuid4

import pytest

from pandrator.web.accounts.identity import initial_personal_workspace
from pandrator.web.api import create_app
from pandrator.web.auth import BootstrapTokenStore
from pandrator.web.models import SessionSetting, WorkspaceSetting
from tests.web_test_support import prepare_web_test_data_root


@pytest.fixture
def api(tmp_path):
    prepare_web_test_data_root(str(tmp_path))
    bootstrap = BootstrapTokenStore()
    token = bootstrap.issue()
    app = create_app(data_root=str(tmp_path), testing=True, bootstrap_tokens=bootstrap)
    client = app.test_client()
    csrf = client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()[
        "csrf_token"
    ]

    def call(method, path, body=None, revision=None):
        headers = {"X-CSRF-Token": csrf}
        if revision is not None:
            headers["If-Match"] = f'"{revision}"'
        response = client.open(path, method=method, json=body, headers=headers)
        return response.status_code, response.get_json()

    call.database = app.extensions["pandrator"]["database"]
    yield call
    call.database.dispose()


def project(api, kind="audiobook"):
    status, created = api(
        "POST", "/api/v1/sessions", {"name": str(uuid4()), "workflow_kind": kind}
    )
    assert status == 201, created
    return created["id"]


def output(api, project_id):
    return api("GET", f"/api/v1/sessions/{project_id}/settings/output")[1]["effective"]


def save_defaults(api, value):
    revision = api("GET", "/api/v1/defaults/output")[1]["revision"]
    return api("PUT", "/api/v1/settings/defaults.output", {"value": value}, revision)


def test_an_audiobook_has_chapters_unless_a_format_was_chosen(api):
    book, dub = project(api), project(api, "voiceover")
    assert output(api, book)["format"] == "m4b"
    assert output(api, dub)["format"] == "wav"

    status, answer = save_defaults(api, {"format": "mp3"})
    assert status == 200, answer
    assert output(api, book)["format"] == "mp3"
    assert output(api, project(api))["format"] == "mp3"


@pytest.mark.parametrize("key", ["title", "album", "cover_artifact_id"])
def test_what_names_one_book_is_no_default(api, key):
    status, answer = save_defaults(api, {key: "The first book", "artist": "A. Reader"})
    assert status == 422
    assert "belong to one project" in str(answer)
    # An empty one says nothing and is left out.
    status, _ = save_defaults(api, {key: "", "artist": "A. Reader"})
    assert status == 200
    assert api("GET", "/api/v1/defaults/output")[1]["value"] == {"artist": "A. Reader"}


def test_the_title_an_older_version_saved_is_passed_over(api):
    with api.database.session() as session:
        session.add(
            WorkspaceSetting(
                workspace_id=initial_personal_workspace(session).id,
                key="defaults.output",
                value_json={"title": "The first book", "genre": "Essay"},
                revision=1,
            )
        )
    found = output(api, project(api))
    assert (found["title"], found["genre"]) == ("", "Essay")
    assert api("GET", "/api/v1/defaults/output")[1]["value"] == {"genre": "Essay"}
    # What was read can be sent back with a change.
    stored = api("GET", "/api/v1/settings/defaults.output")[1]
    assert stored["value"] == {"genre": "Essay"}
    status, answer = save_defaults(api, {**stored["value"], "genre": "Memoir"})
    assert status == 200, answer


@pytest.mark.parametrize("empty", [None, ""])
def test_an_empty_format_is_no_choice(api, empty):
    book, dub = project(api), project(api, "voiceover")
    with api.database.session() as session:
        session.add(
            WorkspaceSetting(
                workspace_id=initial_personal_workspace(session).id,
                key="defaults.output",
                value_json={"format": empty},
                revision=1,
            )
        )
        session.add(SessionSetting(session_id=book, section="output", value_json={"format": empty}))
    assert output(api, book)["format"] == "m4b"
    assert output(api, dub)["format"] == "wav"
