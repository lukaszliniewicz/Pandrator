"""No catalogue route may echo a planted key, including internal reads."""

from __future__ import annotations

import json
import tempfile
from unittest.mock import patch

import pytest

from pandrator.logic import audio_cpp_catalogue, audio_cpp_inventory_data
from pandrator.logic.tts_provider_profiles import list_tts_provider_profiles
from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.credentials.credentials import is_sensitive_field
from pandrator.web.providers import tts_catalogue_service as catalogue_module
from tests.web_test_support import prepare_web_test_data_root

PLANTED = "sk-planted-catalogue-key-987654321"


def _plant(value):
    """Put the planted key in every field that can hold a secret."""

    if isinstance(value, dict):
        result = {
            key: PLANTED if is_sensitive_field(key) else _plant(item) for key, item in value.items()
        }
        for key in ("api_key", "secret", "access_token", "private_key", "password"):
            result.setdefault(key, PLANTED)
        return result
    if isinstance(value, list):
        return [_plant(item) for item in value]
    return value


@pytest.fixture
def planted_client():
    with tempfile.TemporaryDirectory() as directory:
        prepare_web_test_data_root(directory)
        bootstrap = BootstrapTokenStore()
        token = bootstrap.issue()
        app = create_app(data_root=directory, testing=True, bootstrap_tokens=bootstrap)
        client = app.test_client()
        csrf = client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()["csrf_token"]
        service = app.extensions["pandrator"]["tts_catalogue"]
        original_build = service._build_services

        def build(*args, **kwargs):
            built = original_build(*args, **kwargs)
            return (_plant(built[0]), *built[1:])

        try:
            with (
                patch.object(service, "_build_services", side_effect=build),
                patch.object(
                    catalogue_module,
                    "list_tts_provider_profiles",
                    side_effect=lambda: _plant(list_tts_provider_profiles()),
                ),
            ):
                yield client, {"X-CSRF-Token": csrf}, app
        finally:
            app.extensions["pandrator"]["database"].dispose()


def test_every_catalogue_route_and_parameter_form_redacts_the_planted_key(planted_client):
    client, headers, _app = planted_client
    voice = client.post(
        "/api/v1/voices",
        json={"name": "Narrator", "language": "en"},
        headers=headers,
    ).get_json()
    collection = client.post(
        "/api/v1/voice-collections",
        json={"name": "Stories"},
        headers={**headers, "Idempotency-Key": "planted-collection"},
    ).get_json()
    client.patch(
        f"/api/v1/voice-collections/{collection['id']}",
        json={
            "expected_revision": collection["revision"],
            "add_members": [{"kind": "managed", "voice_id": voice["id"]}],
        },
        headers={**headers, "Idempotency-Key": "planted-member"},
    )

    urls = []
    for view in ("full", "compact", "summary"):
        for profiles in ("true", "false"):
            for service_id in (None, "audio_cpp", "xtts"):
                if service_id and view == "summary":
                    continue
                params = {"view": view, "include_profiles": profiles}
                if service_id:
                    params["service_id"] = service_id
                urls.append(("/api/v1/services/tts", params))
    for service_id in ("audio_cpp", "xtts", "openai"):
        urls.append((f"/api/v1/services/tts/{service_id}", {}))
        if service_id == "audio_cpp":
            urls.append(
                (f"/api/v1/services/tts/{service_id}", {"model": "qwen3_tts_1_7b_base_q8_0"})
            )
    urls.extend(
        [
            ("/api/v1/services/stt", {}),
            ("/api/v1/services/audio-cpp/catalogue", {"limit": "20"}),
            ("/api/v1/voices", {}),
            (f"/api/v1/voices/{voice['id']}/samples", {}),
            ("/api/v1/voice-collections", {}),
        ]
    )
    for kind in ("all", "managed", "provider"):
        for extra in (
            {},
            {"limit": "10", "sort": "name"},
            {"query": "Narrator"},
            {"collection_id": collection["id"]},
            {"service_id": "audio_cpp", "ready_only": "false"},
        ):
            urls.append(("/api/v1/voice-catalog", {"kind": kind, **extra}))
    for params in (
        {},
        {"service_id": "audio_cpp"},
        {"service_id": "audio_cpp", "model": "qwen3_tts_1_7b_base_q8_0"},
    ):
        urls.append(("/api/v1/voice-catalog/capabilities", params))

    for url, params in urls:
        response = client.get(url, query_string=params)
        assert response.status_code == 200, (url, params, response.status_code)
        text = response.get_data(as_text=True)
        assert PLANTED not in text, (url, params)

    # Every reader gets the same records of the pinned inventory now, not a copy of its own.
    # An answer that wrote into one would change what the next request sees.
    fresh = audio_cpp_inventory_data.inventory.__wrapped__()
    assert _plain(audio_cpp_inventory_data.inventory()) == _plain(fresh)
    for family in fresh["families"]:
        shared = audio_cpp_inventory_data.family_metadata(family["id"])
        assert _plain(shared) == _plain(family)
    for package in fresh["packages"]:
        shared = audio_cpp_catalogue.package_metadata(package["id"])
        rebuilt = audio_cpp_catalogue._package_metadata_cached.__wrapped__(package["id"])
        assert _plain(shared) == _plain(rebuilt), package["id"]


def _plain(value) -> str:
    return json.dumps(value, sort_keys=True, default=str)
