"""Another account's calls stay out of the server's own network, wherever they are made."""

from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import requests

from pandrator.logic import llm_handler, network_reach
from pandrator.logic.network_reach import (
    AddressNotAllowed,
    NetworkReach,
    is_public_address,
    network_reach_scope,
    normalize_allowed_address,
)
from pandrator.web.db.models import Provider, WorkspaceSetting
from pandrator.web.ownership.provider_identity import NONINITIAL_LLM_PROVIDER_KEYS
from pandrator.web.providers.capabilities import without_host_paths
from pandrator.web.providers.provider_settings import build_llm_settings
from pandrator.web.settings.network_reach import ALLOWED_ADDRESSES_SETTING, workspace_reach_scope
from pandrator.web.workflow.workflow_handlers import WorkflowHandlers
from tests.test_account_authentication_integration import case as case  # noqa: F401
from tests.test_collaboration_authentication import PASSWORD, enable, new_account
from tests.test_tts_discover_sample_http import sample_body

REFUSED = "This workspace may not use"
PUBLIC = "93.184.216.34"


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, redirect_to=""):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.redirect_to = redirect_to
        self.seen = []
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def place(self):
        return f"127.0.0.1:{self.server_port}"


class _Handler(BaseHTTPRequestHandler):
    """Answers like OpenAI, Anthropic and Google at once, or sends the caller on."""

    def _answer(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.seen.append(self.path)
        if self.server.redirect_to:
            self.send_response(307)
            self.send_header("Location", self.server.redirect_to + self.path)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
        body = json.dumps(
            {
                "id": "x",
                "object": "chat.completion",
                "created": 1,
                "model": "m",
                "type": "message",
                "role": "assistant",
                "status": "ok",
                "data": [{"id": "INTERNAL"}],
                "models": [{"name": "INTERNAL"}],
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "INTERNAL"},
                    }
                ],
                "content": [{"type": "text", "text": "INTERNAL"}],
                "stop_reason": "end_turn",
                "candidates": [
                    {
                        "content": {"parts": [{"text": "INTERNAL"}], "role": "model"},
                        "finishReason": "STOP",
                    }
                ],
                "usage": {**usage, "input_tokens": 1, "output_tokens": 1},
                "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1},
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_DELETE = _answer

    def log_message(self, *args):
        pass


@pytest.fixture(autouse=True)
def only_stand_ins(monkeypatch):
    """No test reaches the internet, or a speech service that really runs on this computer.

    The stand-ins listen on ports the system hands out, which are higher.
    """
    connect = socket.socket.connect

    def connect_to_stand_in(self, address):
        if self.family in {socket.AF_INET, socket.AF_INET6} and address[1] < 32768:
            raise ConnectionRefusedError(f"{address} is no stand-in.")
        return connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect_to_stand_in)


@pytest.fixture
def internal():
    server = _Server()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def outside(internal, monkeypatch):
    """A server on the internet that sends every caller on to the internal one."""
    server = _Server(redirect_to=f"http://{internal.place}")
    lookup, check = socket.getaddrinfo, network_reach.resolved_addresses

    def connect_to_stand_in(host, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        return lookup("127.0.0.1" if name == "outside.example" else host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", connect_to_stand_in)
    monkeypatch.setattr(
        network_reach,
        "resolved_addresses",
        lambda host, port: [PUBLIC] if host == "outside.example" else check(host, port),
    )
    server.url = f"http://outside.example:{server.server_port}"
    yield server
    server.shutdown()
    server.server_close()


class _Account:
    def __init__(self, case, client, csrf):
        self.client, self.headers = client, {"X-CSRF-Token": csrf}
        self.app = case.app.extensions["pandrator"]
        self.database = self.app["database"]
        self.workspace = client.get("/api/v1/providers").get_json()["workspace_id"]

    def send(self, method, path, body=None, **headers):
        return self.client.open(
            f"/api/v1{path}", method=method, json=body, headers={**self.headers, **headers}
        )

    def saved_provider(self, base_url, key="openai"):
        """A connection from before the rule, which nobody asked about its address."""
        response = self.send(
            "POST",
            "/providers",
            {
                "provider_key": key,
                "label": f"{key} {base_url}",
                "base_url": "https://api.openai.com/v1",
                "api_key": "an-own-key",
                "options": {"is_custom": True},
            },
        )
        assert response.status_code == 201, response.get_json()
        provider_id = response.get_json()["id"]
        added = self.send(
            "POST", f"/providers/{provider_id}/models", {"model_id": "m", "is_active": True}
        )
        assert added.status_code == 201
        with self.database.immediate_session() as session:
            session.get(Provider, provider_id).base_url = base_url
        return provider_id


@pytest.fixture
def owner(case):
    return _Account(case, case.client, case.csrf)


@pytest.fixture
def alice(case, owner, monkeypatch):
    new_account(case)
    enable(case, monkeypatch)
    client = case.app.test_client()
    login = client.post("/api/v1/auth/login", json={"login_name": "alice", "password": PASSWORD})
    return _Account(case, client, login.get_json()["csrf_token"])


def allow(owner, *addresses, revision="0"):
    response = owner.send(
        "PUT",
        f"/settings/{ALLOWED_ADDRESSES_SETTING}",
        {"value": list(addresses)},
        **{"If-Match": revision},
    )
    assert response.status_code == 200, response.get_json()
    return response.get_json()


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.1.4", "100.64.1.2", "169.254.169.254",
        "0.0.0.0", "224.0.1.1", "240.0.0.1", "::", "::1", "::7f00:1", "fe80::1%eth0",
        "fec0::1", "fd00:ec2::254", "ff0e::1", "::ffff:127.0.0.1", "::ffff:c0a8:104",
        "64:ff9b::7f00:1", "2002:7f00:1::1",
    ],
)  # fmt: skip
def test_an_address_of_the_own_network_is_not_public(address):
    assert not is_public_address(address)


@pytest.mark.parametrize(
    "address", ["8.8.8.8", PUBLIC, "2a00:1450:4001:82a::200e", "::ffff:8.8.8.8", "64:ff9b::808:808"]
)
def test_an_address_on_the_internet_is_public(address):
    assert is_public_address(address)


@pytest.mark.parametrize(
    "host",
    [
        "localhost", "LocalHost.", "127.0.0.1", "[::1]", "[::ffff:127.0.0.1]", "[::ffff:7f00:1]",
        "127.1", "2130706433", "0x7f000001", "017700000001", "0",
    ],
)  # fmt: skip
def test_every_spelling_of_this_computer_is_refused(host):
    with pytest.raises(AddressNotAllowed, match=REFUSED):
        NetworkReach().require_url(f"http://{host}:11434/v1")


@pytest.mark.parametrize("host", ["127.1", "2130706433", "0x7f000001", "017700000001", "0"])
def test_an_old_spelling_is_read_where_the_resolver_does_not_know_it(host, monkeypatch):
    def unknown(*_args, **_kwargs):
        raise socket.gaierror("As Windows answers for these.")

    monkeypatch.setattr(socket, "getaddrinfo", unknown)
    url = f"http://{host}:11434/v1"
    with pytest.raises(AddressNotAllowed, match=REFUSED):
        NetworkReach().require_url(url)
    NetworkReach(frozenset({normalize_allowed_address(f"{host}:11434")})).require_url(url)
    if host != "0":
        NetworkReach(frozenset({"localhost:11434"})).require_url(url)


def test_a_name_must_lead_to_public_addresses_only(monkeypatch):
    found = {"mixed.example": [PUBLIC, "192.168.1.4"], "good.example": [PUBLIC, "8.8.8.8"]}
    monkeypatch.setattr(network_reach, "resolved_addresses", lambda host, port: found[host])
    NetworkReach().require_url("https://good.example/v1")
    with pytest.raises(AddressNotAllowed, match="mixed.example:443"):
        NetworkReach().require_url("https://mixed.example/v1")
    # The administrator allowed this one place, by its address or by the name.
    NetworkReach(frozenset({"192.168.1.4:443"})).require_url("https://mixed.example/v1")
    NetworkReach(frozenset({"mixed.example:443"})).require_url("https://mixed.example/v1")
    with pytest.raises(AddressNotAllowed):
        NetworkReach(frozenset({"192.168.1.4:80"})).require_url("https://mixed.example/v1")


def test_a_name_that_is_not_found_fails_in_the_call_as_before(monkeypatch):
    def nobody_knows_it(*_args, **_kwargs):
        raise socket.gaierror("not found")

    monkeypatch.setattr(socket, "getaddrinfo", nobody_knows_it)
    with network_reach_scope(NetworkReach()), pytest.raises(requests.ConnectionError):
        requests.get("http://nowhere.example/", timeout=2)


def test_allowed_addresses_have_one_spelling():
    assert normalize_allowed_address("http://LocalHost:1234/v1") == "localhost:1234"
    assert normalize_allowed_address("127.0.0.1:1234") == "localhost:1234"
    assert normalize_allowed_address("[::1]:1234") == "localhost:1234"
    assert normalize_allowed_address("Ollama.lan:11434") == "ollama.lan:11434"
    assert normalize_allowed_address("https://models.lan") == "models.lan:443"
    for wrong in ("", "192.168.1.4", "*:80", "ftp://a:21", "a:99999", "a b:80", "u:p@a:80", None):
        with pytest.raises(ValueError, match="Give host and port"):
            normalize_allowed_address(wrong)


def test_only_an_administrator_keeps_the_list(owner, alice):
    saved = allow(owner, "http://127.0.0.1:11434/v1", "localhost:11434", "192.168.1.4:80")
    assert saved["value"] == ["localhost:11434", "192.168.1.4:80"]
    assert saved["setting_scope"] == "installation"
    path = f"/settings/{ALLOWED_ADDRESSES_SETTING}"
    assert alice.send("GET", path).status_code == 403
    refused = alice.send("PUT", path, {"value": ["127.0.0.1:1"]}, **{"If-Match": "1"})
    assert refused.status_code == 403
    wrong = owner.send("PUT", path, {"value": ["192.168.1.4"]}, **{"If-Match": "1"})
    assert wrong.status_code == 422
    assert "Give host and port" in wrong.get_json()["error"]["message"]


def test_an_address_that_cannot_be_read_is_not_saved(owner):
    for address in ("http://[::1/v1", "http://localhost:port/v1", "http:///v1"):
        body = {"provider_key": "openai", "label": address, "base_url": address}
        response = owner.send("POST", "/providers", body)
        assert response.status_code == 422, address
        assert "cannot be read" in response.get_json()["error"]["message"]


def test_a_language_model_in_the_own_network_is_refused_when_saved(alice, internal):
    for place in (internal.place, "192.168.1.4:11434", "[::ffff:127.0.0.1]:80"):
        body = {"provider_key": "openai", "label": place, "base_url": f"http://{place}/v1"}
        response = alice.send("POST", "/providers", body)
        assert response.status_code == 422
        assert response.get_json()["error"]["code"] == "address_not_allowed"
        assert REFUSED in response.get_json()["error"]["message"]
    provider = alice.saved_provider(f"http://{internal.place}/v1")
    etag = {"If-Match": "1"}
    # What was saved before may be renamed or switched off, but not moved to such a place.
    kept = {"label": "Old", "enabled": False, "base_url": f"http://{internal.place}/v1"}
    assert alice.send("PATCH", f"/providers/{provider}", kept, **etag).status_code == 200
    moved = alice.send(
        "PATCH", f"/providers/{provider}", {"base_url": "http://10.0.0.1/v1"}, **{"If-Match": "2"}
    )
    assert moved.status_code == 422
    assert moved.get_json()["error"]["code"] == "address_not_allowed"
    assert internal.seen == []


def test_a_language_model_saved_earlier_is_refused_when_called(owner, alice, internal):
    provider = alice.saved_provider(f"http://{internal.place}/v1")
    refresh = alice.send("POST", f"/providers/{provider}/models/refresh")
    assert refresh.get_json()["detected"] == []
    assert REFUSED in refresh.get_json()["warning"]
    test = alice.send("POST", f"/providers/{provider}/test", {"model_id": "m"})
    assert test.status_code == 422
    assert REFUSED in test.get_json()["error"]["message"]
    assert internal.seen == []

    allow(owner, internal.place)
    refresh = alice.send("POST", f"/providers/{provider}/models/refresh")
    assert refresh.get_json()["detected"] == ["INTERNAL"]
    test = alice.send("POST", f"/providers/{provider}/test", {"model_id": "m"})
    assert test.get_json()["response"] == "INTERNAL"


def test_a_redirect_into_the_own_network_is_refused(alice, internal, outside):
    provider = alice.saved_provider(f"{outside.url}/v1")
    refresh = alice.send("POST", f"/providers/{provider}/models/refresh")
    assert refresh.get_json()["detected"] == []
    assert REFUSED in refresh.get_json()["warning"]
    test = alice.send("POST", f"/providers/{provider}/test", {"model_id": "m"})
    assert test.status_code == 422
    assert REFUSED in test.get_json()["error"]["message"]
    assert outside.seen and internal.seen == []


@pytest.mark.parametrize("key", sorted(NONINITIAL_LLM_PROVIDER_KEYS - {"vertex_ai"}))
@pytest.mark.parametrize("model", ["m", "gpt-5-pro"])
def test_no_provider_follows_a_redirect_into_the_own_network(internal, outside, key, model):
    """LiteLLM has a client of its own for nearly every provider, and all follow redirects."""
    settings = SimpleNamespace(
        provider_configs=[
            {
                "id": "own",
                "name": "Own",
                "provider": key,
                "api_base": outside.url,
                "api_key": "an-own-key",
                "is_custom": True,
                "models": [{"id": model}],
                "request_options": {"api_version": "2024-06-01"} if key == "azure" else {},
                "network_reach": NetworkReach(),
            }
        ],
        default_model=f"custom:own/{model}",
        llm_max_attempts=3,
    )
    with pytest.raises(llm_handler.LLMRequestError, match=REFUSED):
        llm_handler.chat_completion_with_metadata(
            [{"role": "user", "content": "Hello"}], f"custom:own/{model}", settings
        )
    # Asking again changes nothing, so there was one attempt.
    assert len(outside.seen) == 1
    assert internal.seen == []


def test_the_key_file_of_vertex_cannot_name_a_place_in_the_own_network(alice, internal):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    key_file = {
        "type": "service_account",
        "project_id": "p",
        "client_email": "a@b.c",
        "client_id": "1",
        "private_key_id": "1",
        "private_key": private_key.decode(),
        "token_uri": f"http://{internal.place}/token",
    }
    body = {"provider_key": "vertex_ai", "label": "Vertex", "api_key": json.dumps(key_file)}
    provider = alice.send("POST", "/providers", body).get_json()["id"]
    alice.send("POST", f"/providers/{provider}/models", {"model_id": "gemini-x", "is_active": True})
    test = alice.send("POST", f"/providers/{provider}/test", {"model_id": "gemini-x"})
    assert test.status_code == 422
    assert internal.seen == []


def test_calls_from_other_threads_are_held_too(alice, internal):
    """Corrections and translations send several passages at once, each in a thread."""
    provider = alice.saved_provider(f"http://{internal.place}/v1")
    settings, model = build_llm_settings(
        alice.database,
        alice.app["paths"],
        requested_model="m",
        requested_provider_id=provider,
        workspace_id=alice.workspace,
    )
    errors = []

    def call():
        try:
            llm_handler.chat_completion_with_metadata([], model, settings)
        except llm_handler.LLMRequestError as error:
            errors.append(str(error))

    thread = threading.Thread(target=call)
    thread.start()
    thread.join()
    assert REFUSED in errors[0]
    assert internal.seen == []


def test_the_owner_uses_a_model_of_the_own_network_without_any_setting(owner, internal, outside):
    body = {"provider_key": "openai", "label": "Local", "options": {"is_custom": True}}
    for base in (f"http://{internal.place}/v1", f"{outside.url}/v1"):
        created = owner.send("POST", "/providers", {**body, "label": base, "base_url": base})
        assert created.status_code == 201, created.get_json()
        provider = created.get_json()["id"]
        refresh = owner.send("POST", f"/providers/{provider}/models/refresh").get_json()
        assert (refresh["detected"], refresh["warning"]) == (["INTERNAL"], "")
        test = owner.send(
            "POST", f"/providers/{provider}/models", {"model_id": "m", "is_active": True}
        )
        assert test.status_code == 201
        test = owner.send("POST", f"/providers/{provider}/test", {"model_id": "m"})
        assert test.get_json()["response"] == "INTERNAL"


def test_the_owner_uses_a_speech_service_of_the_own_network_without_any_setting(owner, internal):
    record = {"id": "custom", "name": "Custom", "adapter": "openai_compatible"}
    record["api_base"] = f"http://{internal.place}"
    current = owner.client.get("/api/v1/settings/services.tts")
    revision = str(current.get_json()["revision"]) if current.status_code == 200 else "0"
    saved = owner.send(
        "PUT",
        "/settings/services.tts",
        {"value": {"provider_configs": [record]}},
        **{"If-Match": revision},
    )
    assert saved.status_code == 200, saved.get_json()
    refreshed = owner.send("POST", "/services/tts/custom/refresh").get_json()
    service = refreshed.get("service") or refreshed["services"][0]
    assert service["online"] is True
    found = owner.send("POST", "/services/tts/discover", {"base_url": record["api_base"]})
    assert found.status_code == 200, found.get_json()
    assert internal.seen


def test_a_speech_service_in_the_own_network_is_refused(owner, alice, internal):
    """Whether something listens on a port is an answer as well."""
    address = f"http://{internal.place}"
    record = {"id": "custom", "name": "Custom", "api_base": address, "adapter": "openai_compatible"}
    path = "/settings/services.tts"
    refused = alice.send(
        "PUT", path, {"value": {"provider_configs": [record]}}, **{"If-Match": "0"}
    )
    assert refused.status_code == 422
    assert REFUSED in refused.get_json()["error"]["message"]
    switched_off = {"provider_configs": [{**record, "enabled": False}]}
    saved = alice.send("PUT", path, {"value": switched_off}, **{"If-Match": "0"})
    assert saved.status_code == 200, saved.get_json()

    with alice.database.immediate_session() as session:
        row = session.get(WorkspaceSetting, (alice.workspace, "services.tts"))
        row.value_json = {"provider_configs": [record]}
    refreshed = alice.send("POST", "/services/tts/custom/refresh").get_json()
    service = refreshed.get("service") or refreshed["services"][0]
    assert service["online"] is False
    assert REFUSED in service["availability_reason"]
    assert internal.seen == []

    allow(owner, internal.place)
    refreshed = alice.send("POST", "/services/tts/custom/refresh").get_json()
    service = refreshed.get("service") or refreshed["services"][0]
    assert service["online"] is True


def test_the_speech_catalogue_does_not_say_which_ports_answer(alice, internal):
    """Every engine has an address of its own, and the check runs in several threads."""
    engines = ("xtts", "audio_cpp", "silero", "voxcpm", "kokoro", "kobold_qwen", "chatterbox")
    records = [
        {"id": engine, "api_base": f"http://{internal.place}", "connection_mode": "external"}
        for engine in engines
    ]
    with alice.database.immediate_session() as session:
        session.add(
            WorkspaceSetting(
                workspace_id=alice.workspace,
                key="services.tts",
                value_json={"provider_configs": records},
            )
        )
    refreshed = alice.send("POST", "/services/tts/refresh")
    assert refreshed.status_code == 200, refreshed.get_json()
    states = {item["id"]: item for item in refreshed.get_json()["services"]}
    for engine in engines:
        assert states[engine]["online"] is False, engine
        assert REFUSED in states[engine]["availability_reason"], engine
    assert internal.seen == []


def test_every_job_of_another_account_is_held_to_public_addresses(owner, alice, internal, outside):
    """The rule sits around the job, so it holds for each kind and for one added later."""
    from pandrator.web.credentials.manager_proxy import LocalManagerProxy
    from pandrator.web.jobs.jobs import Worker

    results = {}

    def handler(payload, _progress, _cancel):
        name = payload["name"]
        for place in (f"http://{internal.place}/a", f"{outside.url}/b"):
            try:
                results.setdefault(name, []).append(requests.get(place, timeout=5).status_code)
            except AddressNotAllowed:
                results.setdefault(name, []).append("refused")
        return {}

    queue = alice.app["jobs"]
    for name, account in (("owner", owner), ("alice", alice)):
        queue.enqueue("test.call", {"name": name}, workspace_id=account.workspace)
    worker = Worker(queue, "reach-test", handlers={"test.call": handler})
    assert worker.run_once() and worker.run_once()
    assert results == {"owner": [200, 200], "alice": ["refused", "refused"]}

    # The Manager and voice conversion are the program's own, whoever asks for the work.
    from pandrator.logic import rvc_handler

    with workspace_reach_scope(alice.database, alice.workspace):
        with pytest.raises(AddressNotAllowed):
            requests.get(f"http://{internal.place}", timeout=5)
        original, rvc_handler.RVC_API_URL = rvc_handler.RVC_API_URL, f"http://{internal.place}"
        try:
            assert rvc_handler.get_rvc_models() != []
        finally:
            rvc_handler.RVC_API_URL = original
    assert LocalManagerProxy.request_json.__wrapped__


def test_a_download_address_in_the_carrier_range_is_refused(monkeypatch):
    for address in ("100.64.1.2", "::ffff:10.0.0.1", "224.0.1.1"):
        monkeypatch.setattr(
            socket, "getaddrinfo", lambda *_a, found=address, **_k: [(2, 1, 6, "", (found, 443))]
        )
        with pytest.raises(ValueError, match="non-public"):
            WorkflowHandlers._validate_download_url("https://video.invalid/watch?v=1")


def test_an_allowed_address_with_a_zone_is_allowed_on_that_interface_only(monkeypatch):
    reach = NetworkReach(frozenset({normalize_allowed_address("[fe80::1%1]:11434")}))
    reach.require("fe80::1%1", 11434)
    with pytest.raises(AddressNotAllowed, match=REFUSED):
        reach.require("fe80::1%2", 11434)

    # A name keeps the zone beside the address, as the system gives it.
    def lookup(scope):
        return lambda *_args, **_kwargs: [(10, 1, 6, "", ("fe80::1", 11434, 0, scope))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup(1))
    reach.require("speech.example", 11434)
    monkeypatch.setattr(socket, "getaddrinfo", lookup(2))
    with pytest.raises(AddressNotAllowed, match=REFUSED):
        reach.require("speech.example", 11434)


@pytest.mark.parametrize("written", ["http://[fe80::1%25{}]:11434", "[fe80::1%25{}]:11434"])
@pytest.mark.parametrize("zone", ["1", "251", "eth0"])
def test_a_zone_written_as_in_a_url_is_the_one_the_call_sends(written, zone):
    stored = normalize_allowed_address(written.format(zone))
    assert stored == f"[fe80::1%25{zone}]:11434"
    reach = NetworkReach(frozenset({stored}))
    reach.require(f"fe80::1%{zone}", 11434)
    reach.require_url(f"http://[fe80::1%25{zone}]:11434/v1")
    # The page sends the whole list again when one address is added.
    assert normalize_allowed_address(stored) == stored


def test_the_zone_that_is_checked_is_the_one_that_is_connected_to(monkeypatch):
    """``requests`` decodes the address before the check: 251 must not become 1."""
    connected = []

    def connect(address, *_args, **_kwargs):
        connected.append(address[0])
        raise OSError("not in a test")

    monkeypatch.setattr("urllib3.util.connection.create_connection", connect)
    monkeypatch.setattr(network_reach, "resolved_addresses", lambda host, _port: [host])
    for allowed, other in (("1", "251"), ("251", "1")):
        stored = normalize_allowed_address(f"[fe80::1%25{allowed}]:11434")
        with network_reach_scope(NetworkReach(frozenset({stored}))):
            with pytest.raises(requests.ConnectionError):
                requests.get(f"http://[fe80::1%25{allowed}]:11434/v1", timeout=2)
            with pytest.raises(AddressNotAllowed, match=REFUSED):
                requests.get(f"http://[fe80::1%25{other}]:11434/v1", timeout=2)
    assert connected == ["fe80::1%1", "fe80::1%251"]


def test_an_allowed_name_outside_ascii_is_allowed_as_the_call_sends_it(monkeypatch):
    looked_up = []
    monkeypatch.setattr(
        network_reach,
        "resolved_addresses",
        lambda host, port: looked_up.append(host) or ["192.168.1.20"],
    )
    stored = normalize_allowed_address("B\u00fcro.example:11434")
    assert stored == "b\u00fcro.example:11434"  # as the administrator wrote it
    reach = NetworkReach(frozenset({stored}))
    reach.require("xn--bro-hoa.example", 11434)
    reach.require("b\u00fcro.example", 11434)
    # The address looked up is the one the call will ask for, not another spelling of it.
    with pytest.raises(AddressNotAllowed):
        reach.require("fa\u00df.example", 80)
    assert looked_up == ["xn--fa-hia.example"]


@pytest.mark.parametrize("address", ["\u2603.example:11434", "b\u00fcro..example:11434"])
def test_a_name_that_cannot_be_converted_is_refused_when_saved(address):
    with pytest.raises(ValueError, match="is not an address"):
        normalize_allowed_address(address)


def test_a_voice_sample_from_an_address_that_is_not_allowed_says_so(case, alice, internal):
    # Only an administrator may try a new service, also in a workspace of their own.
    new_account(case, "bob", role="administrator")
    client = case.app.test_client()
    login = client.post("/api/v1/auth/login", json={"login_name": "bob", "password": PASSWORD})
    bob = _Account(case, client, login.get_json()["csrf_token"])
    base_url = f"http://{internal.place}"
    answers = [
        bob.send("POST", "/services/tts/discover", {"base_url": base_url}),
        bob.send("POST", "/services/tts/discover/sample", sample_body(base_url)),
    ]
    for answer in answers:
        assert answer.status_code == 422, answer.get_json()
        assert answer.get_json()["error"]["code"] == "address_not_allowed", answer.get_json()
    assert internal.seen == []


def test_the_address_of_a_download_is_no_path_of_the_computer():
    answer = {
        "content_url": "/api/v1/artifacts/abc/content",
        "manifest_content_url": "/api/v1/artifacts/def/content",
        "path": "/home/someone/exports/book.zip",
        "other": "/api/v2/elsewhere",
    }
    assert without_host_paths(answer) == {
        **answer,
        "path": None,
        "other": None,
    }
