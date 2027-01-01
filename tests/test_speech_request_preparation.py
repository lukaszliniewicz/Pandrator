"""Speech requests prepare only what their service uses: endpoints, locks and Vertex tokens."""

from __future__ import annotations

import json
from collections import OrderedDict
from datetime import UTC, datetime, timedelta

import pytest
from google.auth.exceptions import GoogleAuthError
from google.oauth2 import service_account

from pandrator.logic import tts_handler, tts_service_catalogue

EXTERNAL_AUDIO_CPP = {
    "id": "external-audio-cpp",
    "name": "External audio.cpp endpoint",
    "api_base": "http://192.0.2.10:8060",
    "provider": "audio_cpp",
    "adapter": "audio_cpp",
}
SECOND_ENDPOINT = {
    "id": "second-endpoint",
    "name": "Second endpoint",
    "api_base": "http://192.0.2.11:9000",
}


@pytest.fixture
def reads(monkeypatch):
    """Records each read of the saved connections."""
    calls: list[dict] = []
    original = tts_service_catalogue.get_provider_configs

    def counting(settings, **options):
        calls.append(options)
        return original(settings, **options)

    monkeypatch.setattr(tts_service_catalogue, "get_provider_configs", counting)
    return calls


@pytest.mark.parametrize("service", ["Kokoro", "XTTS", "Silero", "VoxCPM", "Google Vertex AI"])
def test_a_service_without_the_dispatch_reads_no_saved_connection(service, reads):
    endpoint, _error = tts_service_catalogue.resolve_openai_audio_endpoint(
        {"service": service, "provider_configs": [EXTERNAL_AUDIO_CPP]}
    )
    assert endpoint is None
    assert reads == []


@pytest.mark.parametrize("service", ["Kokoro", "XTTS"])
def test_a_local_service_takes_no_audio_cpp_lock_beside_a_saved_external_endpoint(
    service, monkeypatch
):
    def refuse(*_args, **_kwargs):
        raise AssertionError("the audio.cpp lock was taken by a service that does not use it")

    monkeypatch.setattr(tts_handler, "_audio_cpp_endpoint_lock_urls", refuse)
    with tts_handler.audio_cpp_endpoint_lock(
        {"service": service, "provider_configs": [EXTERNAL_AUDIO_CPP]}
    ):
        pass


def test_a_custom_service_reads_only_the_connection_it_chose(reads):
    endpoint, _error = tts_service_catalogue.resolve_openai_audio_endpoint(
        {
            "service": "Custom",
            "openai_audio_endpoint": "second-endpoint",
            "provider_configs": [EXTERNAL_AUDIO_CPP, SECOND_ENDPOINT],
        }
    )
    assert endpoint is not None and endpoint["base_url"] == "http://192.0.2.11:9000"
    assert reads == [{"_selected_provider_id": "second-endpoint"}]


def test_a_custom_service_with_none_chosen_still_takes_the_first_by_name(reads):
    endpoint, _error = tts_service_catalogue.resolve_openai_audio_endpoint(
        {"service": "Custom", "provider_configs": [SECOND_ENDPOINT, EXTERNAL_AUDIO_CPP]}
    )
    assert endpoint is not None and endpoint["base_url"] == "http://192.0.2.10:8060"


@pytest.mark.parametrize("service", [None, "", "My own speech server"])
def test_settings_that_name_no_service_of_ours_mean_the_connection_beside_them(service):
    endpoint, _error = tts_service_catalogue.resolve_openai_audio_endpoint(
        {
            "service": service,
            "openai_audio_endpoint": "second-endpoint",
            "provider_configs": [EXTERNAL_AUDIO_CPP, SECOND_ENDPOINT],
        }
    )
    assert endpoint is not None and endpoint["base_url"] == "http://192.0.2.11:9000"


@pytest.mark.parametrize("name", ["audio.cpp", "audio_cpp", "audio-cpp", "audiocpp", "Audio CPP"])
def test_every_spelling_of_audio_cpp_has_its_own_endpoint(name, reads):
    endpoint, _error = tts_service_catalogue.resolve_openai_audio_endpoint(
        {"service": name, "audio_cpp_base_url": "http://192.0.2.12:8060"}
    )
    assert endpoint is not None
    assert endpoint["adapter"] == "audio_cpp"
    assert endpoint["base_url"] == "http://192.0.2.12:8060"


REFUSED_KEY_IDS: set[str] = set()


@pytest.fixture(autouse=True)
def _keys_are_not_withdrawn():
    REFUSED_KEY_IDS.clear()
    yield
    REFUSED_KEY_IDS.clear()


class _FakeCredentials:
    """Stands in for a service-account credentials object; no network."""

    def __init__(self, info: dict) -> None:
        self.info = info
        self.token: str | None = None
        self.expiry: datetime | None = None
        self.refreshes = 0

    @property
    def valid(self) -> bool:
        return (
            self.token is not None and self.expiry is not None and datetime.now(UTC) < self.expiry
        )

    def refresh(self, _request) -> None:
        self.refreshes += 1
        if self.info.get("private_key_id") in REFUSED_KEY_IDS:
            raise GoogleAuthError("invalid_grant: the key was withdrawn")
        self.token = f"token-{self.refreshes}"
        self.expiry = datetime.now(UTC) + timedelta(hours=1)


@pytest.fixture
def vertex(monkeypatch):
    """Counts the credentials objects built from service-account keys."""
    built: list[_FakeCredentials] = []

    def build(info, scopes=None):
        credentials = _FakeCredentials(info)
        built.append(credentials)
        return credentials

    monkeypatch.setattr(service_account.Credentials, "from_service_account_info", build)
    monkeypatch.setattr(tts_handler, "_vertex_credentials", OrderedDict(), raising=False)
    return built


def _vertex_service(key_id: str = "first", project: str = "pandrator-test") -> dict[str, str]:
    info = {
        "type": "service_account",
        "project_id": project,
        "private_key_id": key_id,
        "private_key": "-----BEGIN PRIVATE KEY-----\nfixture\n-----END PRIVATE KEY-----\n",
        "client_email": f"{key_id}@{project}.iam.gserviceaccount.com",
    }
    return {"api_key": json.dumps(info), "vertex_project": project}


def test_vertex_keeps_one_token_for_a_hundred_requests(vertex):
    service = _vertex_service()
    tokens = {tts_handler._vertex_access_token(service)[0] for _ in range(100)}
    assert tokens == {"token-1"}
    assert len(vertex) == 1 and vertex[0].refreshes == 1


def test_vertex_renews_a_token_that_has_run_out(vertex):
    service = _vertex_service()
    assert tts_handler._vertex_access_token(service)[0] == "token-1"
    vertex[0].expiry = datetime.now(UTC) - timedelta(seconds=1)
    assert tts_handler._vertex_access_token(service)[0] == "token-2"
    assert len(vertex) == 1


def test_another_key_gets_its_own_credentials(vertex):
    assert tts_handler._vertex_access_token(_vertex_service("first"))[0] == "token-1"
    assert tts_handler._vertex_access_token(_vertex_service("second"))[0] == "token-1"
    assert tts_handler._vertex_access_token(_vertex_service("first"))[0] == "token-1"
    assert [credentials.info["private_key_id"] for credentials in vertex] == ["first", "second"]


def test_a_key_refused_at_renewal_raises_and_is_not_served_from_memory(vertex):
    service = _vertex_service()
    assert tts_handler._vertex_access_token(service)[0] == "token-1"
    REFUSED_KEY_IDS.add("first")
    vertex[0].expiry = datetime.now(UTC) - timedelta(seconds=1)
    with pytest.raises(tts_handler.TtsConfigurationError):
        tts_handler._vertex_access_token(service)
    # The refused credentials are dropped, so nothing is left to serve from memory.
    assert not tts_handler._vertex_credentials
    with pytest.raises(tts_handler.TtsConfigurationError):
        tts_handler._vertex_access_token(service)


def test_a_changed_key_is_not_served_from_the_old_credentials(vertex):
    assert tts_handler._vertex_access_token(_vertex_service("first"))[0] == "token-1"
    changed = _vertex_service("first", project="pandrator-other")
    tts_handler._vertex_access_token(changed)
    assert len(vertex) == 2
