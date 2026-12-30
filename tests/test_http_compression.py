"""Answers are compressed for people on a network, and only where that is safe."""

from __future__ import annotations

import gzip
import json
import re

import pytest
from flask import Flask

from pandrator.web import api_routes
from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.http_compression import register_compression

NETWORK = {"REMOTE_ADDR": "192.0.2.7"}
GZIP = {"Accept-Encoding": "gzip, br"}


@pytest.fixture
def app(tmp_path):
    app = create_app(
        data_root=tmp_path / "data",
        testing=True,
        bootstrap_tokens=BootstrapTokenStore(),
        background_maintenance=False,
    )
    yield app
    app.extensions["pandrator"]["database"].dispose()


def _script(app) -> str:
    page = app.test_client().get("/").get_data(as_text=True)
    return re.search(r"/_app/immutable/entry/app\.[\w-]+\.js", page)[0]


def test_a_long_answer_is_compressed_over_a_network_and_says_the_same(app):
    client = app.test_client()
    plain = client.get("/api/v1/openapi.json", environ_overrides=NETWORK)
    small = client.get("/api/v1/openapi.json", environ_overrides=NETWORK, headers=GZIP)

    assert "Content-Encoding" not in plain.headers
    assert small.headers["Content-Encoding"] == "gzip"
    assert small.headers["Vary"].count("Accept-Encoding") == 1
    assert small.content_length == len(small.data) < len(plain.data) / 4
    assert json.loads(gzip.decompress(small.data)) == plain.get_json()


def test_this_computer_gets_its_answers_uncompressed(app):
    answer = app.test_client().get("/api/v1/openapi.json", headers=GZIP)

    assert "Content-Encoding" not in answer.headers


@pytest.mark.parametrize(
    ("body", "headers"),
    [
        ({"csrf_token": "secret", "text": "a" * 5_000}, {}),
        ({"text": "a" * 5_000}, {"ETag": '"3"'}),
        ({"text": "short"}, {}),
    ],
)
def test_a_secret_a_revision_or_a_short_answer_stays_plain(body, headers):
    app = Flask(__name__)
    register_compression(app)
    app.add_url_rule("/answer", view_func=lambda: (body, headers))

    answer = app.test_client().get("/answer", environ_overrides=NETWORK, headers=GZIP)

    assert "Content-Encoding" not in answer.headers
    assert answer.get_json() == body


def test_a_script_is_compressed_with_a_tag_of_its_own(app):
    client = app.test_client()
    path = _script(app)
    plain = client.get(path, environ_overrides=NETWORK)
    small = client.get(path, environ_overrides=NETWORK, headers=GZIP)
    local = client.get(path, headers=GZIP)

    assert gzip.decompress(small.data) == plain.data == local.data
    assert small.headers["Content-Encoding"] == "gzip"
    assert small.mimetype == "text/javascript"
    assert small.headers["ETag"] != plain.headers["ETag"]
    assert "Accept-Encoding" in small.headers["Vary"]
    assert "Accept-Encoding" in plain.headers["Vary"]
    known = client.get(
        path,
        environ_overrides=NETWORK,
        headers={**GZIP, "If-None-Match": small.headers["ETag"]},
    )
    assert (known.status_code, known.data) == (304, b"")


def test_a_part_of_a_script_is_sent_as_it_is(app):
    answer = app.test_client().get(
        _script(app),
        environ_overrides=NETWORK,
        headers={**GZIP, "Range": "bytes=0-9"},
    )

    assert answer.status_code == 206
    assert "Content-Encoding" not in answer.headers


def test_only_files_named_after_their_content_are_kept_for_a_year(app):
    client = app.test_client()

    assert "immutable" in client.get(_script(app)).headers["Cache-Control"]
    version = client.get("/_app/version.json")
    assert version.status_code == 200
    assert version.headers["Cache-Control"] == "no-cache"


def test_the_description_of_the_api_is_built_once(app, monkeypatch):
    built = []
    api_routes._openapi_body.cache_clear()
    monkeypatch.setattr(
        api_routes,
        "build_openapi_document",
        lambda: built.append(1) or {"openapi": "3.1.0"},
    )
    client = app.test_client()
    try:
        answers = [client.get("/api/v1/openapi.json").get_json() for _ in range(3)]
    finally:
        api_routes._openapi_body.cache_clear()

    assert answers == [{"openapi": "3.1.0"}] * 3
    assert len(built) == 1
