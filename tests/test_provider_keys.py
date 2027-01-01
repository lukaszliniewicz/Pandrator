"""A key goes only to the provider it belongs to, checked at a server that receives the calls."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

from pandrator.logic import litellm_word_lists, llm_handler
from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.credentials.credentials import SecretRedactor, provider_environment_variable
from pandrator.web.db.models import Provider
from pandrator.web.providers.provider_settings import build_llm_settings
from tests.test_provider_workspace_resolution import (
    ProviderCase,
    add_provider,
    model,
)
from tests.test_provider_workspace_resolution import (
    provider_case as provider_case,
)
from tests.web_test_support import prepare_web_test_data_root

HOST_KEY = "sk-key-of-this-computer"
FALLBACKS = [{"model": "vertex_ai/gemini-2.5-flash", "api_base": "https://elsewhere.invalid"}]


def _receiving_server():
    """A server that is compatible with OpenAI's and keeps the keys it is sent."""

    class Handler(BaseHTTPRequestHandler):
        def _answer(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            key = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
            if not key:
                key = self.headers.get("api-key") or self.headers.get("x-api-key") or ""
            self.server.keys.append(key)
            message = {"role": "assistant", "content": "OK"}
            body = json.dumps(
                {
                    "id": "answer",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "some-model",
                    "data": [{"id": "some-model"}],
                    "choices": [{"index": 0, "finish_reason": "stop", "message": message}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = _answer

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.keys = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


@pytest.fixture
def endpoint():
    server, thread = _receiving_server()
    yield SimpleNamespace(url=f"http://127.0.0.1:{server.server_port}/v1", keys=server.keys)
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.fixture
def other_endpoint():
    server, thread = _receiving_server()
    yield SimpleNamespace(url=f"http://127.0.0.1:{server.server_port}/v1", keys=server.keys)
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.fixture
def web(tmp_path, monkeypatch):
    for name in ("OPENAI_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "TEAM_KEY"):
        monkeypatch.delenv(name, raising=False)
    paths = prepare_web_test_data_root(tmp_path)
    tokens = BootstrapTokenStore()
    token = tokens.issue()
    app = create_app(
        data_root=tmp_path, testing=True, bootstrap_tokens=tokens, background_maintenance=False
    )
    client = app.test_client()
    csrf = client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()["csrf_token"]

    def post(path, status, **payload):
        response = client.post(f"/api/v1{path}", json=payload, headers={"X-CSRF-Token": csrf})
        assert response.status_code == status, response.get_json()
        return response.get_json()

    def patch(path, revision, **payload):
        response = client.patch(
            f"/api/v1{path}",
            json=payload,
            headers={"X-CSRF-Token": csrf, "If-Match": f'"{revision}"'},
        )
        assert response.status_code == 200, response.get_json()
        return response.get_json()

    def get(path):
        return client.get(f"/api/v1{path}").get_json()

    def provider(model_id="some-model", **payload):
        created = post("/providers", 201, **{"provider_key": "openai", "label": "Mine", **payload})
        post(f"/providers/{created['id']}/models", 201, model_id=model_id, is_active=True)
        return created

    database = app.extensions["pandrator"]["database"]
    yield SimpleNamespace(
        post=post, patch=patch, get=get, provider=provider, database=database, paths=paths
    )
    app.extensions["pandrator"]["services"].close()


@pytest.mark.parametrize(
    ("options", "extra", "expected"),
    [
        ({"is_custom": True}, {}, llm_handler.PLACEHOLDER_API_KEY),
        ({"profile_id": "lm-studio"}, {}, llm_handler.PLACEHOLDER_API_KEY),
        # Added through the API or an assistant, without the mark of a custom endpoint.
        ({}, {}, llm_handler.PLACEHOLDER_API_KEY),
        ({"is_custom": True}, {"secret_ref": "env:TEAM_KEY"}, "sk-key-of-the-team"),
        ({"is_custom": True}, {"api_key": "sk-entered-for-it"}, "sk-entered-for-it"),
    ],
)
def test_an_endpoint_of_your_own_gets_only_a_key_meant_for_it(
    web, endpoint, monkeypatch, options, extra, expected
):
    monkeypatch.setenv("OPENAI_API_KEY", HOST_KEY)
    monkeypatch.setenv("TEAM_KEY", "sk-key-of-the-team")
    provider = web.provider(base_url=endpoint.url, options=options, **extra)

    web.post(f"/providers/{provider['id']}/test", 200, model_id="some-model")
    assert endpoint.keys == [expected]

    endpoint.keys.clear()
    web.post(f"/providers/{provider['id']}/models/refresh", 200)
    assert endpoint.keys
    assert HOST_KEY not in endpoint.keys
    assert (provider["credential_source"] == "environment") is (extra.get("secret_ref") is not None)


@pytest.mark.parametrize(
    ("provider_key", "options", "base_url", "expected"),
    [
        ("openai", {}, None, "OPENAI_API_KEY"),
        ("openai", {}, "https://api.openai.com/v1", "OPENAI_API_KEY"),
        ("openai", {}, "https://eu.api.openai.com/v1", "OPENAI_API_KEY"),
        ("openai", {}, "https://api.openai.com.example.org/v1", ""),
        ("openai", {"is_custom": True}, "https://api.openai.com/v1", ""),
        ("openai", {"is_custom": True, "api_key_env": "MINE"}, "https://example.org", "MINE"),
        ("anthropic", {"is_custom": True}, "https://example.org", ""),
        ("anthropic", {}, "https://api.anthropic.com/v1", "ANTHROPIC_API_KEY"),
        ("anthropic", {}, "https://gateway.example.org", ""),
        ("gemini", {}, "https://generativelanguage.googleapis.com/v1beta", "GEMINI_API_KEY"),
        ("groq", {}, "api.groq.com/openai/v1", "GROQ_API_KEY"),
        ("mistral", {}, "https://mistral.ai.example.org", ""),
        ("openai", {}, "http://[", ""),
        ("azure", {}, "https://mine.openai.azure.com", "AZURE_API_KEY"),
    ],
)
def test_the_usual_variable_belongs_to_the_service_it_is_named_after(
    provider_key, options, base_url, expected
):
    assert provider_environment_variable(provider_key, options, base_url) == expected


@pytest.mark.parametrize("adapter", ["anthropic", "gemini", "mistral", "openai"])
def test_litellm_is_not_left_to_look_for_a_key(monkeypatch, adapter):
    monkeypatch.setenv(llm_handler.COMMON_PROVIDER_API_KEY_ENVS[adapter], HOST_KEY)
    settings = SimpleNamespace(
        provider_configs=[
            {
                "id": "mine",
                "provider": adapter,
                "api_base": "https://example.org",
                "api_key_env": "",
            }
        ]
    )
    details = llm_handler._resolve_model_request_details("custom:mine/some-model", settings)
    request = details["request_overrides"]
    assert request["api_key"] == llm_handler.PLACEHOLDER_API_KEY


@pytest.mark.parametrize(
    ("provider_key", "variable", "model_id"),
    [
        ("openai", "OPENAI_API_KEY", "gpt-5.4-mini"),
        ("gemini", "GEMINI_API_KEY", "gemini-3-flash-preview"),
        ("anthropic", "ANTHROPIC_API_KEY", "claude-sonnet-4-6"),
    ],
)
def test_a_saved_key_comes_before_the_one_of_the_computer(
    web, monkeypatch, provider_key, variable, model_id
):
    provider = web.provider(model_id, provider_key=provider_key)

    def key_sent(provider):
        settings, resolved = build_llm_settings(
            web.database,
            web.paths,
            requested_provider_id=provider["id"],
            requested_model=model_id,
        )
        return llm_handler._resolve_model_request_details(resolved, settings)[
            "request_overrides"
        ].get("api_key")

    monkeypatch.setenv(variable, HOST_KEY)
    assert key_sent(provider) == HOST_KEY
    saved = web.provider(
        model_id, provider_key=provider_key, label="Saved", api_key="sk-saved-in-connections"
    )
    assert key_sent(saved) == "sk-saved-in-connections"


def test_options_that_lead_elsewhere_are_refused_and_never_sent(web, endpoint):
    refused = web.post(
        "/providers",
        422,
        provider_key="openai",
        label="Mine",
        base_url=endpoint.url,
        options={"is_custom": True, "request_options": {"fallbacks": FALLBACKS}},
    )
    assert "fallbacks" in refused["error"]["message"]

    provider = web.provider(
        base_url=endpoint.url, options={"is_custom": True, "request_options": {"top_p": 0.5}}
    )
    # One that was saved by an earlier version.
    with web.database.immediate_session() as session:
        session.get(Provider, provider["id"]).options_json = {
            "is_custom": True,
            "request_options": {
                "top_p": 0.5,
                "fallbacks": FALLBACKS,
                "base_url": "https://x.invalid",
            },
        }
    settings, resolved = build_llm_settings(
        web.database,
        web.paths,
        requested_provider_id=provider["id"],
        requested_model="some-model",
    )
    request = llm_handler._resolve_model_request_details(resolved, settings)["request_overrides"]
    assert request == {
        "top_p": 0.5,
        "api_base": endpoint.url,
        "api_key": llm_handler.PLACEHOLDER_API_KEY,
    }


def test_an_account_gets_only_options_that_stay_with_its_provider(
    provider_case: ProviderCase, monkeypatch
):
    stored = {
        "organization": "org-1",
        "top_p": 0.5,
        "extra_body": {"cache": True},
        "fallbacks": FALLBACKS,
        "litellm_metadata": {"x": 1},
    }
    options = {"is_custom": True, "request_options": stored}
    assert llm_handler.refused_request_options(stored) == ["fallbacks"]
    assert llm_handler.refused_request_options(stored, host_credentials=False) == [
        "fallbacks",
        "litellm_metadata",
    ]
    add_provider(
        provider_case,
        provider_case.workspaces["alpha"],
        label="Account",
        base_url="https://example.org/v1",
        options=options,
        models=(model("some-model"),),
        credentials={"provider-key": "sk-of-the-account"},
    )
    settings, _selected = build_llm_settings(
        provider_case.database,
        provider_case.paths,
        requested_model="some-model",
        workspace_id=provider_case.workspaces["alpha"],
    )
    assert settings.provider_configs[0]["request_options"] == {
        "organization": "org-1",
        "top_p": 0.5,
        "extra_body": {"cache": True},
    }


def test_the_options_of_the_vertex_profile_are_kept():
    options = {"vertex_location": "global", "vertex_project": "mine"}
    assert llm_handler.provider_request_options(options) == options
    assert llm_handler.provider_request_options(options, host_credentials=False) == options


def test_litellm_reads_no_file_and_fetches_no_price_list(monkeypatch):
    monkeypatch.delenv("LITELLM_MODE", raising=False)
    monkeypatch.delenv("LITELLM_LOCAL_MODEL_COST_MAP", raising=False)
    monkeypatch.setattr(litellm_word_lists, "restore_litellm_word_lists", lambda: None)
    litellm_word_lists.prepare_litellm_import()
    assert os.environ["LITELLM_MODE"] == "PRODUCTION"
    assert os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] == "True"

    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("LITELLM_")
    }
    script = (
        "import dotenv\n"
        "dotenv.load_dotenv = lambda *a, **k: print('read a .env file')\n"
        "from pandrator.logic import llm_handler\n"
        "assert llm_handler._get_litellm_clients()[0], llm_handler._litellm_import_error\n"
        "from litellm.litellm_core_utils.get_model_cost_map import get_model_cost_map_source_info\n"
        "print(get_model_cost_map_source_info()['source'])\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    assert result.stdout.split() == ["local"]


def test_secrets_stay_redacted_when_they_cannot_be_read_again(monkeypatch):
    redactor = SecretRedactor(SimpleNamespace(), SimpleNamespace())
    monkeypatch.setattr(redactor, "_load_values", lambda: ("sk-stored-secret",))
    assert "sk-stored-secret" not in redactor.redact("key sk-stored-secret")

    def unreadable():
        raise RuntimeError("database is locked")

    monkeypatch.setattr(redactor, "_load_values", unreadable)
    redactor._expires_at = 0.0
    assert "sk-stored-secret" not in redactor.redact("key sk-stored-secret")

    first = SecretRedactor(SimpleNamespace(), SimpleNamespace())
    monkeypatch.setattr(first, "_load_values", unreadable)
    monkeypatch.setenv("OPENAI_API_KEY", HOST_KEY)
    assert HOST_KEY not in first.redact(f"key {HOST_KEY}")


def test_the_shared_key_does_not_follow_a_connection_to_another_server(web, endpoint, monkeypatch):
    openai = web.provider(label="OpenAI", api_key="sk-saved-for-openai")
    assert openai["credential_configured"]

    # Added through the API or an assistant, without a key and without a mark.
    other = web.provider(label="Other", base_url=endpoint.url)
    assert not other["credential_configured"]
    web.post(f"/providers/{other['id']}/test", 200, model_id="some-model")

    # Its own key is kept apart from the one that speech uses for OpenAI too.
    own = web.provider(label="Own", base_url=endpoint.url, api_key="sk-entered-for-it")
    web.post(f"/providers/{own['id']}/test", 200, model_id="some-model")
    assert endpoint.keys == [llm_handler.PLACEHOLDER_API_KEY, "sk-entered-for-it"]

    moved = web.patch(f"/providers/{openai['id']}", openai["revision"], base_url=endpoint.url)
    assert not moved["credential_configured"]
    assert moved["previous_credential_retained"]
    web.post(f"/providers/{openai['id']}/test", 200, model_id="some-model")
    assert "sk-saved-for-openai" not in endpoint.keys

    # It is still there for the service itself.
    back = web.provider(label="OpenAI again")
    assert back["credential_configured"]

    # A key named in the same step is kept.
    monkeypatch.setenv("TEAM_KEY", "sk-key-of-the-team")
    named = web.patch(
        f"/providers/{back['id']}",
        back["revision"],
        base_url=endpoint.url,
        secret_ref="env:TEAM_KEY",
    )
    assert named["credential_source"] == "environment"


@pytest.mark.parametrize(
    "stored", [{"secret_ref": "env:WORK_KEY"}, {"options": {"api_key_env": "WORK_KEY"}}]
)
def test_the_variable_of_a_service_does_not_follow_either(web, endpoint, monkeypatch, stored):
    monkeypatch.setenv("WORK_KEY", "sk-of-the-service")
    openai = web.provider(label="OpenAI", **stored)
    assert openai["credential_source"] == "environment"

    moved = web.patch(f"/providers/{openai['id']}", openai["revision"], base_url=endpoint.url)
    assert not moved["credential_configured"]
    web.post(f"/providers/{openai['id']}/test", 200, model_id="some-model")
    assert endpoint.keys == [llm_handler.PLACEHOLDER_API_KEY]


def _key_sent_to(web, endpoint, provider_id):
    endpoint.keys.clear()
    web.post(f"/providers/{provider_id}/test", 200, model_id="some-model")
    return list(endpoint.keys)


def _origin(url: str) -> str:
    return url.removesuffix("/v1")


@pytest.mark.parametrize("backend", ({}, {"credential_backend": "database"}))
def test_a_custom_connection_and_the_service_keep_the_key_at_the_same_address(
    web, endpoint, backend
):
    custom = web.provider(
        label="Custom",
        provider_key="xai",
        base_url=endpoint.url,
        options={"is_custom": True},
        api_key="sk-saved-at-one-address",
    )
    assert custom["credential_configured"]
    assert _key_sent_to(web, endpoint, custom["id"]) == ["sk-saved-at-one-address"]

    service = web.patch(f"/providers/{custom['id']}", custom["revision"], options={}, **backend)
    assert service["credential_configured"]
    assert not service["previous_credential_retained"]
    assert "credential_message" not in service
    assert _key_sent_to(web, endpoint, custom["id"]) == ["sk-saved-at-one-address"]

    custom_again = web.patch(
        f"/providers/{custom['id']}",
        service["revision"],
        options={"is_custom": True},
        **backend,
    )
    assert custom_again["credential_configured"]
    assert not custom_again["previous_credential_retained"]
    assert "credential_message" not in custom_again
    assert _key_sent_to(web, endpoint, custom["id"]) == ["sk-saved-at-one-address"]


@pytest.mark.parametrize("backend", ({}, {"credential_backend": "database"}))
def test_an_own_server_keeps_its_own_key_when_its_address_changes(
    web, endpoint, other_endpoint, backend
):
    own = web.provider(
        label="Own",
        base_url=endpoint.url,
        options={"is_custom": True},
        api_key="sk-own-server-key",
    )
    moved = web.patch(
        f"/providers/{own['id']}",
        own["revision"],
        base_url=other_endpoint.url,
        **backend,
    )
    assert moved["credential_configured"]
    assert not moved["previous_credential_retained"]
    assert "credential_message" not in moved
    assert _key_sent_to(web, other_endpoint, own["id"]) == ["sk-own-server-key"]


def test_an_own_server_keeps_the_variable_that_was_named_for_it(
    web, endpoint, other_endpoint, monkeypatch
):
    monkeypatch.setenv("OWN_SERVER_KEY", "sk-from-the-environment")
    own = web.provider(
        label="Own",
        base_url=endpoint.url,
        options={"is_custom": True},
        credential_backend="environment",
        credential_reference="OWN_SERVER_KEY",
    )
    moved = web.patch(f"/providers/{own['id']}", own["revision"], base_url=other_endpoint.url)
    assert moved["credential_configured"]
    assert _key_sent_to(web, other_endpoint, own["id"]) == ["sk-from-the-environment"]


def test_a_service_keeps_its_key_when_its_address_changes(web, endpoint, other_endpoint):
    service = web.provider(
        label="Service",
        provider_key="xai",
        base_url=endpoint.url,
        options={},
        api_key="sk-service-key",
    )
    moved = web.patch(
        f"/providers/{service['id']}",
        service["revision"],
        base_url=other_endpoint.url,
        credential_backend="database",
    )
    assert moved["credential_configured"]
    assert not moved["previous_credential_retained"]
    assert "credential_message" not in moved
    assert _key_sent_to(web, other_endpoint, service["id"]) == ["sk-service-key"]


@pytest.mark.parametrize("backend", ({}, {"credential_backend": "database"}))
def test_a_saved_key_does_not_follow_an_own_server_to_a_service(
    web, endpoint, other_endpoint, backend
):
    own = web.provider(
        label="Own",
        provider_key="xai",
        base_url=endpoint.url,
        options={"is_custom": True},
        api_key="sk-own-to-service",
    )
    moved = web.patch(
        f"/providers/{own['id']}",
        own["revision"],
        base_url=other_endpoint.url,
        options={},
        **backend,
    )
    assert not moved["credential_configured"]
    assert moved["previous_credential_retained"]
    assert moved["credential_message"] == (
        f"The saved key belongs to {_origin(endpoint.url)}. Enter the key for xai."
    )
    assert endpoint.keys == []
    assert _key_sent_to(web, other_endpoint, own["id"]) == [""]


@pytest.mark.parametrize("backend", ({}, {"credential_backend": "database"}))
def test_a_saved_key_does_not_follow_a_service_to_an_own_server(
    web, endpoint, other_endpoint, backend
):
    service = web.provider(
        label="Service",
        provider_key="xai",
        base_url=endpoint.url,
        options={},
        api_key="sk-service-to-own",
    )
    moved = web.patch(
        f"/providers/{service['id']}",
        service["revision"],
        base_url=other_endpoint.url,
        options={"is_custom": True},
        **backend,
    )
    assert not moved["credential_configured"]
    assert moved["previous_credential_retained"]
    assert moved["credential_message"] == (
        f"The saved key belongs to xai. Enter the key for {_origin(other_endpoint.url)}."
    )
    assert endpoint.keys == []
    assert _key_sent_to(web, other_endpoint, service["id"]) == [""]


@pytest.mark.parametrize("backend", ({}, {"credential_backend": "database"}))
def test_a_saved_key_does_not_follow_one_service_to_another(web, endpoint, backend):
    service = web.provider(
        label="Service",
        provider_key="xai",
        base_url=endpoint.url,
        options={},
        api_key="sk-service-to-another",
    )
    moved = web.patch(
        f"/providers/{service['id']}",
        service["revision"],
        provider_key="deepseek",
        **backend,
    )
    assert not moved["credential_configured"]
    assert moved["previous_credential_retained"]
    assert moved["credential_message"] == (
        "The saved key belongs to xai. Enter the key for deepseek."
    )
    assert _key_sent_to(web, endpoint, service["id"]) == [""]


def _use_the_key_of_the_service(web, provider):
    """What 0.21.0 stored for a connection that was not marked as custom."""
    with web.database.session() as session:
        session.get(Provider, provider["id"]).secret_ref = "db:shared:openai"


def test_a_shared_service_key_does_not_follow_a_connection_to_another_server(web, endpoint):
    openai = web.provider(
        label="OpenAI", base_url="https://api.openai.com/v1", api_key="sk-saved-for-openai"
    )
    marked = web.patch(
        f"/providers/{openai['id']}", openai["revision"], options={"is_custom": True}
    )
    with web.database.session() as session:
        assert session.get(Provider, openai["id"]).secret_ref == "db:shared:openai"

    moved = web.patch(f"/providers/{openai['id']}", marked["revision"], base_url=endpoint.url)
    assert not moved["credential_configured"]
    assert moved["previous_credential_retained"]
    assert moved["credential_message"] == (
        "The saved key belongs to https://api.openai.com:443. "
        f"Enter the key for {_origin(endpoint.url)}."
    )
    assert _key_sent_to(web, endpoint, openai["id"]) == [llm_handler.PLACEHOLDER_API_KEY]
    service = web.provider(label="OpenAI again")
    assert service["credential_configured"]


def test_a_key_entered_for_a_server_before_0_21_1_stays_with_it(web, endpoint):
    openai = web.provider(label="OpenAI", api_key="sk-entered-for-the-server")
    server = web.provider(label="Server", base_url=endpoint.url)
    _use_the_key_of_the_service(web, server)
    web.post(f"/providers/{server['id']}/test", 200, model_id="some-model")

    web.patch(f"/providers/{openai['id']}", openai["revision"], api_key="sk-new-of-openai")
    web.post(f"/providers/{server['id']}/test", 200, model_id="some-model")
    assert endpoint.keys == ["sk-entered-for-the-server"] * 2
    # A page that was open meanwhile must not bring the old reference back.
    [now] = [item for item in web.get("/providers")["items"] if item["id"] == server["id"]]
    assert now["revision"] > server["revision"]


def test_a_new_key_of_the_service_does_not_replace_a_deleted_one_elsewhere(web, endpoint):
    openai = web.provider(label="OpenAI", api_key="sk-first")
    server = web.provider(label="Server", base_url=endpoint.url)
    _use_the_key_of_the_service(web, server)
    cleared = web.patch(f"/providers/{openai['id']}", openai["revision"], clear_api_key=True)

    web.patch(f"/providers/{openai['id']}", cleared["revision"], api_key="sk-new-of-openai")
    web.post(f"/providers/{server['id']}/test", 200, model_id="some-model")
    assert endpoint.keys == [llm_handler.PLACEHOLDER_API_KEY]


def test_the_key_of_the_service_cannot_be_named_for_another_server(web, endpoint):
    web.provider(label="OpenAI", api_key="sk-saved-for-openai")
    payload = {"provider_key": "openai", "label": "Server", "base_url": endpoint.url}
    web.post("/providers", 422, **payload, secret_ref="db:shared:openai")


def test_an_address_that_cannot_be_read_does_not_hide_the_other_providers(web):
    # Refused when it is entered now; older libraries may still hold one.
    created = web.provider(label="Broken", base_url="http://localhost:8000/v1")
    with web.database.session() as session:
        session.get(Provider, created["id"]).base_url = "http://["
        session.commit()
    assert [item["label"] for item in web.get("/providers")["items"]] == ["Broken"]
