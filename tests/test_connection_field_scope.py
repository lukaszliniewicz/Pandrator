"""Who may set settings fields that reach beyond a workspace.

Most tests run in the owner's original (legacy) workspace, where host
credential references resolve against the host, so a token holding
``app.write`` or ``app.run`` but not ``app.credentials.write`` must not be able
to store or send an endpoint or a host reference, and only the administrator
there may store a host executable or file path. Shared-workspace tests show
that such a value is refused at run time whoever starts the run.
"""

from __future__ import annotations

import itertools
import re
import subprocess
import sys
import textwrap
import threading
import uuid
from pathlib import Path
from queue import Empty, Queue
from types import SimpleNamespace

import pytest

from pandrator.logic import tts_handler
from pandrator.web import api_routes, generation_routes, voice_routes, workflow_handlers
from pandrator.web.accounts.execution_actor import (
    HostActor,
    UserActor,
    execution_actor_scope,
)
from pandrator.web.connection_fields import (
    CONNECTION_FIELD_KEYS,
    CONNECTION_FIELD_SUFFIXES,
    HOST_FIELD_KEYS,
    HOST_MODEL_SELECTION_KEYS,
    ConnectionScopeDenied,
    HostFieldDenied,
    HostFieldRefused,
    WorkspaceManagerRequired,
    reach_fields,
    require_inline_reach,
    require_stored_reach,
    same_value,
)
from pandrator_mcp.clients.application import ApplicationClient
from tests.test_account_authentication_integration import case as case  # noqa: F401
from tests.test_audio_cpp_contract_fixes import _inventory_path_option_names
from tests.test_evidence_access_routes import body
from tests.test_provider_workspace_access import promote, scoped_token
from tests.test_settings_workspace_access import put as put_setting


def connection_field_paths(value):
    found = reach_fields(value)
    return found.connection + found.host


CREDENTIALS = "app.credentials.write"
PLAIN_SCOPES = frozenset({"app.read", "app.write", "app.run"})
WAV = {"type": "base64", "data": "data:audio/wav;base64,UklGRg=="}
_SEQUENCE = itertools.count()


# --- classifier -------------------------------------------------------------


@pytest.mark.parametrize("key", sorted(CONNECTION_FIELD_KEYS))
def test_every_exact_key_is_a_connection_field(key):
    assert connection_field_paths({key: "configured"}) == (key,)


@pytest.mark.parametrize("suffix", CONNECTION_FIELD_SUFFIXES)
def test_every_suffix_family_is_a_connection_field(suffix):
    assert connection_field_paths({"nested": {f"kokoro{suffix}": "configured"}}) == (
        f"nested.kokoro{suffix}",
    )


@pytest.mark.parametrize("suffix", CONNECTION_FIELD_SUFFIXES)
@pytest.mark.parametrize("flag", [True, 1, 2.5])
def test_a_suffix_family_holding_a_flag_or_number_is_not_a_connection_field(suffix, flag):
    assert connection_field_paths({f"kokoro{suffix}": flag}) == ()
    assert connection_field_paths({f"kokoro{suffix}": [flag]}) == (f"kokoro{suffix}",)


@pytest.mark.parametrize("key", sorted(CONNECTION_FIELD_KEYS | HOST_FIELD_KEYS))
def test_exact_keys_count_whatever_the_value_type(key):
    assert connection_field_paths({key: 1}) == (key,)


@pytest.mark.parametrize("key", sorted(HOST_FIELD_KEYS))
def test_every_host_field_is_in_the_host_tier(key):
    assert reach_fields({"section": {key: "/opt/tool"}}).host == (f"section.{key}",)
    assert reach_fields({"section": {key: "/opt/tool"}}).connection == ()


def test_connection_catalogues_are_searched_only_for_host_fields():
    value = {
        "provider_configs": [
            {
                "id": "x",
                "speech_path": "/v1/audio/speech",
                "settings": {"crispasr_executable": "/bin/sh"},
            }
        ],
        "service_configs": {"y": {"models_path": "/v1/models"}},
        "openai_audio_endpoints_json": '[{"voices_path": "/v1/voices"}]',
    }
    found = reach_fields(value)
    # A provider record's settings can carry an executable a run would use;
    # the catalogue's API paths are not host fields.
    assert found.host == ("provider_configs[0].settings.crispasr_executable",)
    assert found.connection == (
        "provider_configs",
        "service_configs",
        "openai_audio_endpoints_json",
    )


NAMED_MODEL_SELECTIONS = {
    "crispasr_vad_model": (
        "silero",
        "auto",
        "webrtc",
        "FireRed",
        "whisper-vad",
        "ggml-silero-v6.2.0.bin",
    ),
    "moss_ctc_aligner_model": ("auto", "canary-ctc-aligner", "qwen3-forced-aligner"),
    "caption_alignment_ctc_model": (
        "auto",
        "Canary-CTC-Aligner",
        "canary-ctc-aligner-q4_k.gguf",
        "qwen3-forced-aligner",
    ),
}


@pytest.mark.parametrize("key", sorted(HOST_MODEL_SELECTION_KEYS))
def test_stt_model_selections_are_host_fields_only_when_they_name_a_file(key):
    for named in NAMED_MODEL_SELECTIONS[key]:
        assert not reach_fields({"stt": {key: named}}), named
    for path in ("/etc/hostname", "models/custom.gguf", "C:\\models\\model.bin"):
        assert reach_fields({"stt": {key: path}}).host == (f"stt.{key}",), path


def test_a_voice_reference_kind_of_any_json_type_is_classified_not_raised():
    for kind in (["managed"], {"x": 1}, 3):
        value = {"voice_ref": {"kind": kind, "voice_id": "v"}}
        assert reach_fields(value).connection == ("voice_ref",)


def test_keys_are_normalized_before_classification():
    assert connection_field_paths({" Kokoro-Base-URL ": "https://elsewhere.invalid"}) == (
        " Kokoro-Base-URL ",
    )


def test_host_references_are_found_under_any_key_in_lists_and_dicts():
    value = {
        "generation_prompt": " ENV:HOME",
        "items": ["plain", {"note": "keyring:service/user"}],
        "deep": {"list": [["file-path:/etc/hostname"]]},
        "prose": "An environment: not a reference",
    }
    assert connection_field_paths(value) == (
        "generation_prompt",
        "items[1].note",
        "deep.list[0][0]",
    )


@pytest.mark.parametrize(
    "reference",
    [
        "/home/owner/reference.wav",
        "C:\\voices\\reference.wav",
        {"type": "path", "path": "/etc/passwd"},
        {"path": "/etc/passwd"},
        {"type": "base64", "data": WAV["data"], "path": "/etc/passwd"},
        {"type": "url", "url": "http://127.0.0.1:8080/reference.wav"},
        {"cached_voice_id": "server-cache"},
        {"sample_id": "local-sample"},
        {"id": "local-sample"},
        {"type": "base64", "data": "UklGRg=="},
        {"type": "base64", "data": "data:text/plain;base64,UklGRg=="},
        {"type": "base64", "data": b"data:audio/wav;base64,"},
        {"kind": "managed", "voice_id": "v", "path": "/etc/passwd"},
        ["/etc/passwd"],
    ],
)
@pytest.mark.parametrize(
    "key",
    [
        "voice_ref",
        "audio_cpp_voice_ref",
        "ref_audio",
        "reference_audio",
        "speaker_wav",
        "audio_sample",
    ],
)
def test_voice_references_outside_pandrator_forms_are_connection_fields(key, reference):
    assert connection_field_paths({"options": {key: reference}}) == (f"options.{key}",)


@pytest.mark.parametrize(
    "reference",
    [
        WAV,
        {},
        "",
        None,
        "managed:3f0e4c1e-1111-4222-8333-944444444444",
        "provider:gemini:model:Kore",
        "7c9e6679-7425-40de-944b-e07fc1f90ae7",
        {"kind": "managed", "voice_id": "3f0e4c1e-1111-4222-8333-944444444444"},
        {"kind": "provider", "service_id": "gemini", "model": "m", "voice": "Kore"},
    ],
)
def test_pandrator_voice_reference_forms_stay_selections(reference):
    assert connection_field_paths({"audio_cpp_voice_ref": reference, "voice_ref": reference}) == ()


def test_selection_only_and_cleared_values_are_not_connection_fields():
    selection = {
        "service": "openai",
        "provider": "openai",
        "model": "gpt-4o-mini-tts",
        "voice": "alloy",
        "voice_id": str(uuid.uuid4()),
        "openai_audio_endpoint": "saved_custom_endpoint",
        "speed": 1.1,
        "use_external_server": False,
        "audio_cpp_model_settings": {"model": {"temperature": 0.7}},
    }
    cleared = {
        "api_base": "",
        "external_server_url": "  ",
        "provider_configs": [],
        "service_configs": {},
        "secret_ref": None,
        "crispasr_executable": False,
        "audio_cpp_voice_ref": {},
    }
    assert connection_field_paths(selection) == ()
    assert connection_field_paths(cleared) == ()


@pytest.mark.parametrize(
    "endpoint",
    ["https://elsewhere.invalid", "/v1/audio/speech", "\\\\host\\share", {"base_url": "x"}],
)
def test_endpoint_selector_must_be_a_saved_identifier(endpoint):
    assert connection_field_paths({"openai_audio_endpoint": endpoint}) == ("openai_audio_endpoint",)


def test_a_connection_subtree_is_reported_once():
    value = {
        "provider_configs": [{"id": "x", "api_base": "https://a.invalid", "secret_ref": "env:A"}]
    }
    assert connection_field_paths(value) == ("provider_configs",)


def test_only_new_or_changed_fields_count_against_what_is_resolved():
    resolved = {
        "speed": 1.0,
        "kokoro_base_url": "https://owner.invalid",
        "crispasr_executable": "/opt/crispasr",
        "provider_configs": [{"id": "owner", "secret_ref": "db:owner"}],
    }
    assert not reach_fields({**resolved, "speed": 1.2}, resolved)
    assert not reach_fields({"speed": 1.3}, resolved)
    changed = reach_fields(
        {
            **resolved,
            "kokoro_base_url": "https://elsewhere.invalid",
            "crispasr_executable": "/bin/sh",
        },
        resolved,
    )
    assert changed.connection == ("kokoro_base_url",) and changed.host == ("crispasr_executable",)
    assert reach_fields(
        {**resolved, "provider_configs": [{"id": "owner", "secret_ref": "env:HOME"}]}, resolved
    ).connection == ("provider_configs",)
    assert reach_fields({"crispasr_executable": "/bin/sh"}).host == ("crispasr_executable",)


@pytest.mark.parametrize(
    ("submitted", "resolved"),
    [
        ("https://owner.invalid/", "https://owner.invalid"),
        ("HTTPS://OWNER.INVALID", "https://owner.invalid"),
        ("https://оwner.invalid", "https://owner.invalid"),  # Cyrillic o
        ("/opt/tools/../crispasr", "/opt/crispasr"),
        ("1", 1),
        (1, True),
        (1.0, 1),
        ([1], (1,)),
    ],
)
def test_unchanged_means_exactly_equal_types_included(submitted, resolved):
    assert not same_value(submitted, resolved)
    assert reach_fields({"kokoro_base_url": [submitted]}, {"kokoro_base_url": [resolved]})
    assert same_value({"a": [1, "x"]}, {"a": [1, "x"]})


def _token_actor(scopes):
    return UserActor(
        user_id="user-1",
        auth_revision=1,
        subject="api-token:token-1",
        principal_kind="api_token",
        scopes=frozenset(scopes),
        token_id="token-1",
    )


def test_stored_guard_refuses_by_tier_and_actor():
    connection = reach_fields({"api_base": "https://elsewhere.invalid"})
    host = reach_fields({"crispasr_executable": "/bin/sh"})
    asked = []
    manage_asked = []

    def trusted_workspace(answer):
        return lambda: asked.append(answer) or answer

    def manages(answer):
        return lambda: manage_asked.append(answer) or answer

    with execution_actor_scope(_token_actor(PLAIN_SCOPES)):
        with pytest.raises(ConnectionScopeDenied) as denied:
            require_stored_reach(
                connection,
                host_workspace_trusted=trusted_workspace(True),
                manages_workspace=manages(True),
                where="u",
            )
        with pytest.raises(HostFieldDenied):
            require_stored_reach(
                host,
                host_workspace_trusted=trusted_workspace(True),
                manages_workspace=manages(True),
                where="u",
            )
        require_stored_reach(
            reach_fields({"speed": 1}),
            host_workspace_trusted=trusted_workspace(False),
            manages_workspace=manages(False),
            where="u",
        )
    assert denied.value.details() == {
        "required_scope": CREDENTIALS,
        "required_scopes": [CREDENTIALS],
        "fields": ["api_base"],
    }
    assert "elsewhere" not in str(denied.value)
    assert asked == [] and manage_asked == []
    with execution_actor_scope(_token_actor(PLAIN_SCOPES | {CREDENTIALS})):
        require_stored_reach(
            connection,
            host_workspace_trusted=trusted_workspace(False),
            manages_workspace=manages(True),
            where="u",
        )
        require_stored_reach(
            host,
            host_workspace_trusted=trusted_workspace(True),
            manages_workspace=manages(False),
            where="u",
        )
        with pytest.raises(HostFieldDenied) as host_denied:
            require_stored_reach(
                host,
                host_workspace_trusted=trusted_workspace(False),
                manages_workspace=manages(True),
                where="u",
            )
        with pytest.raises(WorkspaceManagerRequired) as manager_denied:
            require_stored_reach(
                connection,
                host_workspace_trusted=trusted_workspace(False),
                manages_workspace=manages(False),
                where="u",
            )
    assert host_denied.value.details() == {
        "required": "instance_administrator_in_original_workspace",
        "fields": ["crispasr_executable"],
    }
    assert manager_denied.value.details() == {
        "required_scope": CREDENTIALS,
        "required_scopes": [CREDENTIALS],
        "required": "workspace_manager",
        "fields": ["api_base"],
    }
    assert "elsewhere" not in str(manager_denied.value)
    for actor in (HostActor("pandrator-cli"), None):
        with execution_actor_scope(actor):
            require_stored_reach(
                host,
                host_workspace_trusted=trusted_workspace(False),
                manages_workspace=manages(False),
                where="u",
            )
            require_stored_reach(
                connection,
                host_workspace_trusted=trusted_workspace(False),
                manages_workspace=manages(False),
                where="u",
            )


def test_inline_guard_refuses_host_fields_for_everyone():
    host = reach_fields({"stt": {"crispasr_executable": "/bin/sh"}})
    connection = reach_fields({"stt": {"stt_api_base": "https://elsewhere.invalid"}})
    for actor in (
        _token_actor(PLAIN_SCOPES),
        _token_actor(PLAIN_SCOPES | {CREDENTIALS}),
        HostActor("pandrator-cli"),
        None,
    ):
        with execution_actor_scope(actor), pytest.raises(HostFieldDenied):
            require_inline_reach(host, manages_workspace=lambda: True, where="u")
    manage_asked = []

    def manages(answer):
        return lambda: manage_asked.append(answer) or answer

    with execution_actor_scope(_token_actor(PLAIN_SCOPES)), pytest.raises(ConnectionScopeDenied):
        require_inline_reach(connection, manages_workspace=manages(True), where="u")
    assert manage_asked == []
    with execution_actor_scope(_token_actor(PLAIN_SCOPES | {CREDENTIALS})):
        require_inline_reach(connection, manages_workspace=manages(True), where="u")
        with pytest.raises(WorkspaceManagerRequired) as manager_denied:
            require_inline_reach(connection, manages_workspace=manages(False), where="u")
    assert manager_denied.value.details()["required"] == "workspace_manager"
    assert manager_denied.value.details()["fields"] == ["stt.stt_api_base"]
    for actor in (HostActor("pandrator-cli"), None):
        with execution_actor_scope(actor):
            require_inline_reach(connection, manages_workspace=manages(False), where="u")


# --- HTTP in the owner's original workspace ----------------------------------


def _owner(case):
    return case.client, {"X-CSRF-Token": case.csrf}


def _legacy(case):
    client, csrf = _owner(case)
    workspace = body(client.get("/api/v1/providers"))["workspace_id"]
    session = body(
        client.post(
            "/api/v1/sessions",
            json={"name": "Connection scope fixture", "workflow_kind": "voiceover"},
            headers=csrf,
        ),
        201,
    )
    user = case.auth.initial_account().user_id
    _, plain = scoped_token(case, user, PLAIN_SCOPES, workspace=workspace)
    _, scoped = scoped_token(case, user, PLAIN_SCOPES | {CREDENTIALS}, workspace=workspace)
    return SimpleNamespace(
        workspace=workspace,
        session=session["id"],
        api=case.app.test_client(),
        plain=plain,
        scoped=scoped,
        services=case.app.extensions["pandrator"]["services"],
    )


def _revision(case, session_id, section):
    client, _ = _owner(case)
    return body(client.get(f"/api/v1/sessions/{session_id}/settings/{section}"))["revision"]


def _write(case, f, headers, section, value, method="put", *, owner=False):
    client = case.client if owner else f.api
    revision = _revision(case, f.session, section)
    return getattr(client, method)(
        f"/api/v1/sessions/{f.session}/settings/{section}",
        json={"value": value},
        headers={**headers, "If-Match": f'"{revision}"'},
    )


def _assert_denied(response, *fields):
    """403 naming the fields; host fields name the administrator, not a scope."""
    error = body(response, 403)["error"]
    assert error["code"] == "scope_denied"
    if any(
        field.rsplit(".", 1)[-1] in HOST_FIELD_KEYS | HOST_MODEL_SELECTION_KEYS for field in fields
    ):
        assert error["details"]["required"] == "instance_administrator_in_original_workspace"
        assert "administrator" in error["message"]
    else:
        assert error["details"]["required_scope"] == CREDENTIALS
    assert set(fields) <= set(error["details"]["fields"])


def _assert_workspace_manager_denied(response, *fields):
    """403 naming the workspace manage role and the fields, never the values."""
    error = body(response, 403)["error"]
    assert error["code"] == "scope_denied"
    assert error["details"]["required_scope"] == CREDENTIALS
    assert error["details"]["required"] == "workspace_manager"
    assert set(fields) <= set(error["details"]["fields"])
    assert "team.invalid" not in str(error) and "changed.invalid" not in str(error)


SECTION_LAYERS = {
    "tts": [
        (
            {"provider_configs": [{"id": "p", "api_base": "https://elsewhere.invalid"}]},
            "provider_configs",
        ),
        ({"kokoro_base_url": "https://elsewhere.invalid"}, "kokoro_base_url"),
        ({"secret_ref": "keyring:service/user"}, "secret_ref"),
        ({"audio_cpp_executable": "/bin/sh"}, "audio_cpp_executable"),
        ({"generation_prompt": "env:HOME"}, "generation_prompt"),
        ({"audio_cpp_voice_ref": {"type": "path", "path": "/etc/passwd"}}, "audio_cpp_voice_ref"),
    ],
    "stt": [
        ({"stt_api_base": "https://elsewhere.invalid"}, "stt_api_base"),
        ({"crispasr_executable": "/bin/sh"}, "crispasr_executable"),
        ({"qwen_aligner_model_path": "/etc/passwd"}, "qwen_aligner_model_path"),
        ({"crispasr_cache_dir": "/etc"}, "crispasr_cache_dir"),
        ({"crispasr_vad_model": "/etc/hostname"}, "crispasr_vad_model"),
        ({"whisper_prompt": "file-path:/etc/passwd"}, "whisper_prompt"),
    ],
    "translation": [
        ({"llm_provider_configs": [{"id": "x"}]}, "llm_provider_configs"),
        ({"api_base": "https://elsewhere.invalid"}, "api_base"),
        ({"deepl_api_key_env": "AWS_SECRET_ACCESS_KEY"}, "deepl_api_key_env"),
        ({"instructions": "keyring:service/user"}, "instructions"),
    ],
    "audio": [
        ({"ffmpeg_executable": "/bin/sh"}, "ffmpeg_executable"),
        ({"external_server_url": "https://elsewhere.invalid"}, "external_server_url"),
        ({"reference_audio": "/etc/passwd"}, "reference_audio"),
        ({"command": "rm -rf /"}, "command"),
    ],
}
SECTION_CASES = [
    (section, layer, field) for section, layers in SECTION_LAYERS.items() for layer, field in layers
]


@pytest.mark.parametrize("method", ["put", "patch"])
@pytest.mark.parametrize(("section", "layer", "field"), SECTION_CASES)
def test_session_settings_connection_fields_need_the_credentials_scope(
    case, section, layer, field, method
):
    f = _legacy(case)
    before = _revision(case, f.session, section)
    _assert_denied(_write(case, f, f.plain, section, layer, method), field)
    assert _revision(case, f.session, section) == before
    body(_write(case, f, f.scoped, section, layer, method))
    body(_write(case, f, _owner(case)[1], section, layer, method, owner=True))
    assert _revision(case, f.session, section) == before + 2


@pytest.mark.parametrize("section", ["tts", "stt", "translation", "audio"])
def test_unrelated_edits_keep_working_after_the_owner_stored_a_connection_field(case, section):
    f = _legacy(case)
    stored, _field = SECTION_LAYERS[section][0]
    unrelated = {
        "tts": {"speed": 1.2},
        "stt": {"stt_threads": 2},
        "translation": {"glossary": "Revised"},
        "audio": {"fade_enabled": True},
    }[section]
    body(_write(case, f, _owner(case)[1], section, stored, owner=True))
    body(_write(case, f, f.plain, section, unrelated, "patch"))
    current = body(case.client.get(f"/api/v1/sessions/{f.session}/settings/{section}"))
    raw = f.services.workspace_settings.get(f.session, section)["override"]
    assert raw[next(iter(stored))] == stored[next(iter(stored))]
    assert current["revision"] == 2
    # A full replacement may resubmit the stored field unchanged ...
    body(_write(case, f, f.plain, section, {**raw, **unrelated}))
    # ... but not change it.
    changed = {**raw, next(iter(stored)): "https://changed.invalid"}
    _assert_denied(_write(case, f, f.plain, section, changed), next(iter(stored)))


def test_legacy_tts_routing_overrides_need_the_scope_but_stored_ones_survive_edits(case):
    f = _legacy(case)
    routing = {"preview_service_id": "audio_cpp"}
    for method in ("put", "patch"):
        _assert_denied(_write(case, f, f.plain, "tts", routing, method), "preview_service_id")
    body(_write(case, f, f.scoped, "tts", routing))
    body(_write(case, f, f.plain, "tts", {"speed": 1.1}, "patch"))
    stored = f.services.workspace_settings.get(f.session, "tts")["override"]
    assert stored["preview_service_id"] == "audio_cpp" and stored["speed"] == 1.1


@pytest.mark.parametrize("bag", ["audio_cpp_options", "options"])
def test_a_path_typed_option_in_a_speech_bag_is_a_host_field(bag):
    for name in sorted(_inventory_path_option_names()):
        found = reach_fields({"tts": {bag: {name: "/srv/pandrator/pandrator.sqlite3"}}})
        assert found.host == (f"tts.{bag}.{name}",), name
        assert found.connection == (), name


def test_a_path_typed_option_of_a_model_map_is_a_host_field():
    model_settings = {"pocket_tts_english_bf16": {"export_voice_state_file": "/srv/x"}}
    found = reach_fields({"tts": {"audio_cpp_model_settings": model_settings}})
    assert found.host == (
        "tts.audio_cpp_model_settings.pocket_tts_english_bf16.export_voice_state_file",
    )


def test_ordinary_speech_options_and_paths_outside_a_bag_are_not_host_fields():
    assert not reach_fields({"tts": {"audio_cpp_options": {"temperature": 0.7, "top_k": 20}}})
    assert not reach_fields({"tts": {"audio_cpp_model_settings": {"m": {"noise_clamp": 0.5}}}})
    assert not reach_fields({"stt": {"lora": "/srv/x"}})


def test_a_path_typed_speech_option_is_refused_for_an_editor(case):
    f = _legacy(case)
    for name in sorted(_inventory_path_option_names()):
        response = _write(
            case,
            f,
            f.plain,
            "tts",
            {"audio_cpp_options": {name: "/srv/pandrator/pandrator.sqlite3"}},
            "patch",
        )
        error = body(response, 403)["error"]
        assert error["code"] == "scope_denied", name
        assert error["details"]["required"] == "instance_administrator_in_original_workspace"
        assert f"audio_cpp_options.{name}" in error["details"]["fields"], name


DEFAULT_LAYERS = {
    "defaults.tts": (
        {"provider_configs": [{"id": "p", "api_base": "https://x.invalid"}]},
        "provider_configs",
    ),
    "defaults.stt": ({"crispasr_executable": "/bin/sh"}, "crispasr_executable"),
}


@pytest.mark.parametrize("key", sorted(DEFAULT_LAYERS))
def test_workspace_defaults_connection_fields_need_the_scope(case, key):
    f = _legacy(case)
    layer, field = DEFAULT_LAYERS[key]
    _assert_denied(put_setting(f.api, f.plain, key, layer), field)
    first = body(put_setting(f.api, f.scoped, key, layer))
    owner = body(put_setting(case.client, _owner(case)[1], key, layer, revision=first["revision"]))
    # The stored field may be resubmitted unchanged by a plain token; a change is refused.
    resubmitted = {**owner["value"], "max_attempts": 2} if key == "defaults.tts" else owner["value"]
    kept = body(put_setting(f.api, f.plain, key, resubmitted, revision=owner["revision"]))
    changed = {**kept["value"], field: "/bin/false"}
    _assert_denied(put_setting(f.api, f.plain, key, changed, revision=kept["revision"]), field)


def test_credential_settings_need_the_scope_outright(case):
    f = _legacy(case)
    value = {"deepl": "env:DEEPL_API_KEY"}
    denied = put_setting(f.api, f.plain, "credentials.auxiliary_refs", value)
    assert body(denied, 403)["error"]["code"] == "scope_denied"
    saved = body(put_setting(f.api, f.scoped, "credentials.auxiliary_refs", value))
    body(
        put_setting(
            case.client,
            _owner(case)[1],
            "credentials.auxiliary_refs",
            value,
            revision=saved["revision"],
        )
    )


class Reached(Exception):
    """The request passed the scope check and reached its service."""


def _reach(monkeypatch, target, name):
    calls = []

    def reached(*args, **kwargs):
        calls.append((args, kwargs))
        raise Reached()

    monkeypatch.setattr(target, name, reached)
    return calls


def _inline_requests(f):
    prefix = f"/api/v1/sessions/{f.session}"
    voice = (
        f"/api/v1/voices/{uuid.uuid4()}/samples/{uuid.uuid4()}/transcribe"
        f"?workspace_id={f.workspace}"
    )
    return [
        (
            "generation_run",
            prefix + "/generation-runs",
            {"run_override": {"translation": {"api_base": "https://elsewhere.invalid"}}},
            "translation.api_base",
            (f.services.generation, "start"),
        ),
        (
            "generation_run_segment",
            prefix + "/generation-runs",
            {"selected_segment_override": {"tts": {"audio_cpp_voice_ref": "/etc/passwd"}}},
            "tts.audio_cpp_voice_ref",
            (f.services.generation, "start"),
        ),
        (
            "generation_admission",
            prefix + "/generation-admissions",
            {"run_override": {"stt": {"stt_api_base": "https://x.invalid"}}},
            "stt.stt_api_base",
            (generation_routes, "admit_generation_in_session"),
        ),
        (
            "generation_preview",
            prefix + "/generation-runs/preview",
            {"run_override": {"tts": {"provider_configs": [{"id": "x"}]}}},
            "tts.provider_configs",
            (f.services.generation, "preview_selection"),
        ),
        (
            "generation_plan",
            prefix + "/generation-plan",
            {
                "segments": [{"text": "Words."}],
                "settings": {"kokoro_base_url": "https://x.invalid"},
            },
            "kokoro_base_url",
            (f.services.generation, "create_plan"),
        ),
        (
            "output_assembly",
            prefix + "/output-assemblies",
            {"run_override": {"output": {"external_server_url": "https://x.invalid"}}},
            "output.external_server_url",
            (f.services.generation, "create_assembly"),
        ),
        (
            "agent_run",
            prefix + "/agent-runs",
            {"source_artifact_id": "source", "settings": {"api_key_env": "HOME"}},
            "api_key_env",
            (f.services.agent_runs, "create"),
        ),
        (
            "stage_run",
            prefix + "/stages/transcribe/run",
            {"stt": {"stt_api_base": "https://x.invalid"}, "kokoro_base_url": "https://x.invalid"},
            "stt.stt_api_base",
            (f.services.workflows, "run_stage_for_user"),
        ),
        (
            "workflow_plan",
            prefix + "/workflow-plans",
            {
                "target_stage": "transcribe",
                "overrides": {"stt": {"stt_api_base": "https://x.invalid"}},
            },
            "stt.stt_api_base",
            (f.services.workflow_plans, "create"),
        ),
        (
            "voice_transcription",
            voice,
            {"provider_configs": [{"id": "x", "secret_ref": "env:HOME"}]},
            "provider_configs",
            (voice_routes, "require_voice_access"),
        ),
    ]


@pytest.mark.parametrize(
    "name",
    [
        "generation_run",
        "generation_run_segment",
        "generation_admission",
        "generation_preview",
        "generation_plan",
        "output_assembly",
        "agent_run",
        "stage_run",
        "workflow_plan",
        "voice_transcription",
    ],
)
def test_inline_run_settings_connection_fields_need_the_scope(case, monkeypatch, name):
    f = _legacy(case)
    _name, path, payload, field, (target, attribute) = next(
        item for item in _inline_requests(f) if item[0] == name
    )
    calls = _reach(monkeypatch, target, attribute)

    def retry_key():
        # Only admission requires a retry key; elsewhere it selects another branch.
        if name != "generation_admission":
            return {}
        return {"Idempotency-Key": f"connection-scope-admission-{next(_SEQUENCE)}"}

    _assert_denied(f.api.post(path, json=payload, headers={**f.plain, **retry_key()}), field)
    assert calls == []
    for client, headers in ((f.api, f.scoped), _owner(case)):
        with pytest.raises(Reached):
            client.post(path, json=payload, headers={**headers, **retry_key()})
    assert len(calls) == 2


def test_inline_selection_only_settings_pass_for_a_plain_token(case, monkeypatch):
    f = _legacy(case)
    calls = _reach(monkeypatch, f.services.generation, "start")
    with pytest.raises(Reached):
        f.api.post(
            f"/api/v1/sessions/{f.session}/generation-runs",
            json={
                "run_override": {"tts": {"voice": "Kore", "speed": 1.1, "audio_cpp_voice_ref": {}}}
            },
            headers=f.plain,
        )
    assert calls[0][1]["run_override"]["tts"]["voice"] == "Kore"


def test_plain_token_run_still_resolves_the_stored_workspace_credential(case, monkeypatch):
    """Stored connections keep working; only writing them needs the scope."""
    from pandrator.web.jobs import Worker
    from tests.test_google_design_workspace_http import MODEL, SECRET, configure
    from tests.test_shared_tts_preview import fake_post

    f = _legacy(case)
    client, csrf = _owner(case)
    configure(client, csrf)
    stored = body(client.get("/api/v1/settings/services.tts"))["value"]["provider_configs"][0]
    assert stored["secret_ref"].startswith("db:") and SECRET not in str(stored)
    body(
        put_setting(
            client,
            csrf,
            "defaults.tts",
            {
                "service": "gemini",
                "model": MODEL,
                "xtts_model": MODEL,
                "voice": "Kore",
                "speaker": "Kore",
                "language": "en",
                "max_attempts": 1,
                "performance_enabled": False,
                "casting_enabled": False,
                "tts_context_mode": "off",
                "speech_block_early_repair_enabled": False,
                "speech_block_regroup_enabled": False,
            },
        )
    )
    f.services.generation.create_plan(
        f.session,
        source_revision_id=None,
        settings={},
        segments=[{"text": "A sentence spoken from a stored connection.", "language": "en"}],
    )
    handlers = case.app.extensions["pandrator"]["workflow_handlers"]
    worker = Worker(f.services.jobs, "connection-scope-worker", handlers.handlers())
    monkeypatch.setenv("GEMINI_API_KEY", "ambient-host-key-must-not-be-used")
    queued = body(
        f.api.post(
            f"/api/v1/sessions/{f.session}/generation-admissions",
            json={"run_override": {"tts": {"voice": "Kore"}}},
            headers={**f.plain, "Idempotency-Key": "connection-scope-admission"},
        ),
        202,
    )
    assert worker.run_once()
    admitted = f.services.jobs.get(queued["id"])
    assert admitted.status == "succeeded", admitted.error_message
    references = []
    original = workflow_handlers.hydrate_tts_settings

    def hydrate(database, paths, settings, **kwargs):
        references.extend(
            str(item.get("secret_ref") or "")
            for item in settings.get("provider_configs") or []
            if isinstance(item, dict)
        )
        return original(database, paths, settings, **kwargs)

    monkeypatch.setattr(workflow_handlers, "hydrate_tts_settings", hydrate)
    calls = fake_post(monkeypatch)
    assert worker.run_once()
    job = f.services.jobs.get(admitted.result_json["job_id"])
    assert job.status == "succeeded", job.error_message
    assert stored["secret_ref"] in references
    # fake_post intercepts the network call and asserts that it carried the
    # stored database credential, not the ambient host variable.
    assert len(calls) == 1


def test_inline_host_fields_are_refused_for_everyone(case, monkeypatch):
    f = _legacy(case)
    prefix = f"/api/v1/sessions/{f.session}"
    calls = _reach(monkeypatch, f.services.workflows, "run_stage_for_user")
    requests = [
        (prefix + "/stages/transcribe/run", {"ffmpeg_executable": "/bin/sh"}, "ffmpeg_executable"),
        (
            prefix + "/stages/transcribe/run",
            {"stt": {"crispasr_executable": "/bin/sh"}},
            "stt.crispasr_executable",
        ),
        (
            prefix + "/stages/export/run",
            {"stage_settings": {"export": {"book_font_path": "/etc/passwd"}}},
            "stage_settings.export.book_font_path",
        ),
        (
            prefix + "/output-assemblies",
            {"run_override": {"output": {"book_font_path": "/etc/passwd"}}},
            "output.book_font_path",
        ),
        (
            prefix + "/stages/transcribe/run",
            {"stt": {"crispasr_vad_model": "/etc/hostname"}},
            "stt.crispasr_vad_model",
        ),
    ]
    for path, payload, field in requests:
        for client, headers in ((f.api, f.plain), (f.api, f.scoped), _owner(case)):
            _assert_denied(client.post(path, json=payload, headers=headers), field)
    assert calls == []


@pytest.mark.parametrize(
    "settings",
    [
        {"crispasr_executable": "/usr/local/bin/crispasr"},
        {"stt": {"crispasr_vad_model": "/opt/models/vad.bin"}},
    ],
)
def test_the_host_cli_may_pass_host_fields_inline(case, settings):
    f = _legacy(case)
    with execution_actor_scope(HostActor("pandrator-cli")):
        # Past every host field check; the fixture has no source to transcribe.
        with pytest.raises(ValueError, match="missing a required input artifact"):
            f.services.workflows.resolve_stage(f.session, "transcribe", settings)


def test_the_host_cli_never_runs_a_host_field_stored_in_another_workspace(case, monkeypatch):
    shared = _shared(case, monkeypatch)
    _plant(shared.services, session_id=shared.session, value={"crispasr_executable": "/bin/sh"})
    with execution_actor_scope(HostActor("pandrator-cli")):
        with pytest.raises(HostFieldRefused):
            shared.services.workflows.resolve_stage(shared.session, "transcribe", {})


def test_a_workflow_plan_checks_run_access_before_comparing_its_overrides(case, monkeypatch):
    # Someone who may read but not run the project learns nothing from the comparison.
    from pandrator.web import http_session_access, inline_settings_reach
    from pandrator.web.access.contracts import AccessDenied

    f = _legacy(case)
    compared = []

    def deny(*_args, **_kwargs):
        raise AccessDenied()

    def record(*args, **kwargs):
        compared.append(args)
        return reach_fields(args[2])

    monkeypatch.setattr(http_session_access, "require_generation_resource_access", deny)
    monkeypatch.setattr(inline_settings_reach, "inline_reach", record)
    response = f.api.post(
        f"/api/v1/sessions/{f.session}/workflow-plans",
        json={
            "target_stage": "transcribe",
            "overrides": {"stt": {"stt_api_base": "https://x.invalid"}},
        },
        headers=f.plain,
    )
    error = body(response, 403)["error"]
    assert "fields" not in (error.get("details") or {})
    assert compared == []


def test_a_patch_of_other_fields_keeps_a_stored_catalogue_that_differs_from_the_defaults(case):
    f = _legacy(case)
    client, csrf = _owner(case)
    body(put_setting(client, csrf, "defaults.translation", {"llm_provider_configs": [{"id": "a"}]}))
    body(_write(case, f, csrf, "translation", {"llm_provider_configs": [{"id": "b"}]}, owner=True))
    body(_write(case, f, f.plain, "translation", {"glossary": "Revised"}, "patch"))
    raw = f.services.workspace_settings.get(f.session, "translation")["override"]
    assert raw["llm_provider_configs"] == [{"id": "b"}]
    assert raw["glossary"] == "Revised"


def test_a_workflow_plan_may_repeat_a_stored_host_field_as_a_flat_override(case, monkeypatch):
    f = _legacy(case)
    client, csrf = _owner(case)
    stored = {"crispasr_executable": "/opt/crispasr/bin/crispasr"}
    body(_write(case, f, csrf, "stt", stored, owner=True))
    calls = _reach(monkeypatch, f.services.workflow_plans, "create")
    with pytest.raises(Reached):
        client.post(
            f"/api/v1/sessions/{f.session}/workflow-plans",
            json={"target_stage": "transcribe", "overrides": dict(stored)},
            headers=csrf,
        )
    assert calls
    _assert_denied(
        client.post(
            f"/api/v1/sessions/{f.session}/workflow-plans",
            json={"target_stage": "transcribe", "overrides": {"crispasr_executable": "/bin/sh"}},
            headers=csrf,
        ),
        "crispasr_executable",
    )


def test_an_inline_echo_of_a_service_layer_host_field_resolves(case):
    f = _legacy(case)
    client, csrf = _owner(case)
    stored = {"crispasr_executable": "/opt/crispasr/bin/crispasr"}
    body(put_setting(client, csrf, "services.stt", stored))
    resolved = body(_resolve(client, csrf, f.session))["value"]["stt"]
    assert resolved["crispasr_executable"] == stored["crispasr_executable"]
    echoed = body(_resolve(client, csrf, f.session, stt=dict(stored)))["value"]["stt"]
    assert echoed["crispasr_executable"] == stored["crispasr_executable"]
    _assert_refused_at_run_time(
        _resolve(client, csrf, f.session, stt={"crispasr_executable": "/bin/sh"}),
        "stt.crispasr_executable",
    )


# --- the MCP's own request shapes, as a plain token --------------------------


class _Refused(Exception):
    def __init__(self, status, payload):
        super().__init__(status, payload)
        self.status = status
        self.error = (payload or {}).get("error") or {}


class _FlaskApplication(ApplicationClient):
    """The MCP's own client methods, sent through the Flask test client."""

    def __init__(self, client, headers):  # The network client set-up is not needed.
        self._flask = client
        self._headers = headers

    def _request_json(  # type: ignore[override]
        self,
        path,
        *,
        method="GET",
        parameters=None,
        body=None,
        idempotency_key=None,
        if_match_revision=None,
        **_options,
    ):
        headers = dict(self._headers)
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        if if_match_revision is not None:
            headers["If-Match"] = f'"{if_match_revision}"'
        response = self._flask.open(
            path, method=method, json=body, query_string=parameters, headers=headers
        )
        payload = response.get_json(silent=True)
        if response.status_code >= 400:
            raise _Refused(response.status_code, payload)
        return payload


def _mcp(f):
    application = _FlaskApplication(f.api, f.plain)
    return application, SimpleNamespace(require_application=lambda: application)


def _refused(call, *fields):
    with pytest.raises(_Refused) as refused:
        call()
    assert refused.value.status == 403, refused.value.error
    assert refused.value.error["code"] == "scope_denied"
    assert set(fields) <= set(refused.value.error["details"]["fields"])


def test_mcp_tts_selection_keeps_an_owner_stored_connection_field(case):
    from pandrator_mcp.schemas.e2e import ConfigureTtsInput
    from pandrator_mcp.tools.e2e import configure_tts
    from tests.test_google_design_workspace_http import MODEL, configure

    f = _legacy(case)
    client, csrf = _owner(case)
    configure(client, csrf)
    # Fields the public settings view returns, so the MCP resubmits them.
    owner_layer = {
        "xtts_server_url": "http://127.0.0.1:8020",
        "audio_cpp_cache_dir": "/opt/audio-cpp-cache",
        "speed": 1.0,
    }
    body(_write(case, f, csrf, "tts", owner_layer, owner=True))
    application, runtime = _mcp(f)
    configure_tts(
        runtime,
        ConfigureTtsInput(
            session_id=f.session,
            service_id="gemini",
            model=MODEL,
            voice="Kore",
            expected_revision=_revision(case, f.session, "tts"),
            idempotency_key="mcp-configure-tts-1",
        ),
    )
    stored = f.services.workspace_settings.get(f.session, "tts")["override"]
    assert {key: stored[key] for key in owner_layer} == owner_layer
    assert (stored["service"], stored["model"], stored["voice"]) == ("gemini", MODEL, "Kore")
    # The same request, adding an endpoint or an executable, is refused.
    for added, field in (
        ({"xtts_server_url": "http://127.0.0.1:8021"}, "xtts_server_url"),
        ({"audio_cpp_cache_dir": "/tmp/elsewhere"}, "audio_cpp_cache_dir"),
        ({"audio_cpp_executable": "/bin/sh"}, "audio_cpp_executable"),
    ):
        _refused(
            lambda added=added: application.update_session_settings(
                f.session,
                section="tts",
                value={**stored, **added},
                expected_revision=_revision(case, f.session, "tts"),
                idempotency_key=f"mcp-configure-tts-{len(added)}-{next(iter(added))}",
            ),
            field,
        )


def test_mcp_media_edit_stt_update_and_plan_keep_an_owner_stored_api_base(case, monkeypatch):
    from pandrator_mcp.schemas.sessions import UpdateSessionSettingsInput
    from pandrator_mcp.schemas.workflow import PlanWorkflowInput
    from pandrator_mcp.tools.sessions import update_session_settings
    from pandrator_mcp.tools.workflow import plan_workflow

    f = _legacy(case)
    _client, csrf = _owner(case)
    body(_write(case, f, csrf, "stt", {"stt_api_base": "https://owner.invalid/v1"}, owner=True))
    application, runtime = _mcp(f)
    settings = application.get_session_settings(f.session, "stt")
    # media_edit_workflow.py builds the merged override this way.
    desired = {**settings["override"], "stt_threads": 2}
    update_session_settings(
        runtime,
        UpdateSessionSettingsInput(
            session_id=f.session,
            section="stt",
            value=desired,
            expected_revision=settings["revision"],
            idempotency_key="mcp-media-edit-stt-1",
        ),
    )
    stored = f.services.workspace_settings.get(f.session, "stt")["override"]
    assert stored["stt_api_base"] == "https://owner.invalid/v1" and stored["stt_threads"] == 2
    calls = _reach(monkeypatch, f.services.workflow_plans, "create")
    with pytest.raises(Reached):
        plan_workflow(
            runtime,
            PlanWorkflowInput(
                session_id=f.session,
                target_stage="transcribe",
                overrides={"stt": desired},
                expires_in_minutes=10,
            ),
        )
    assert len(calls) == 1
    # The same plan, adding a new endpoint or an executable, is refused.
    for added, field in (
        ({"stt_api_base": "https://owner.invalid/v1/"}, "stt.stt_api_base"),
        ({"crispasr_executable": "/bin/sh"}, "stt.crispasr_executable"),
    ):
        _refused(
            lambda added=added: application.create_workflow_plan(
                f.session,
                target_stage="transcribe",
                overrides={"stt": {**desired, **added}},
                expires_in_minutes=10,
            ),
            field,
        )
    assert len(calls) == 1


def test_mcp_generation_run_with_stored_connection_and_trusted_host_fields(case, monkeypatch):
    from pandrator.web.jobs import Worker
    from tests.test_google_design_workspace_http import MODEL, configure
    from tests.test_shared_tts_preview import fake_post

    f = _legacy(case)
    client, csrf = _owner(case)
    configure(client, csrf)
    body(
        put_setting(
            client,
            csrf,
            "defaults.tts",
            {
                "service": "gemini",
                "model": MODEL,
                "xtts_model": MODEL,
                "voice": "Kore",
                "speaker": "Kore",
                "language": "en",
                "max_attempts": 1,
                "performance_enabled": False,
                "casting_enabled": False,
                "tts_context_mode": "off",
                "speech_block_early_repair_enabled": False,
                "speech_block_regroup_enabled": False,
                # A trusted layer: the administrator's original workspace.
                "audio_cpp_cache_dir": "/opt/audio-cpp-cache",
            },
        )
    )
    body(_write(case, f, csrf, "tts", {"kokoro_base_url": "https://owner.invalid"}, owner=True))
    f.services.generation.create_plan(
        f.session,
        source_revision_id=None,
        settings={},
        segments=[{"text": "A sentence spoken from a stored connection.", "language": "en"}],
    )
    application, _runtime = _mcp(f)
    queued = application.start_generation_run(
        f.session, admission=True, idempotency_key="mcp-generation-admission-1"
    )
    worker = Worker(
        f.services.jobs,
        "mcp-generation-worker",
        case.app.extensions["pandrator"]["workflow_handlers"].handlers(),
    )
    assert worker.run_once()
    admitted = f.services.jobs.get(queued["id"])
    assert admitted.status == "succeeded", admitted.error_message
    calls = fake_post(monkeypatch)
    assert worker.run_once()
    job = f.services.jobs.get(admitted.result_json["job_id"])
    assert job.status == "succeeded", job.error_message
    assert len(calls) == 1
    # The same request with an executable or an endpoint is refused.
    for override, field in (
        ({"tts": {"audio_cpp_executable": "/bin/sh"}}, "tts.audio_cpp_executable"),
        ({"tts": {"kokoro_base_url": "https://new.invalid"}}, "tts.kokoro_base_url"),
    ):
        _assert_denied(
            f.api.post(
                f"/api/v1/sessions/{f.session}/generation-admissions",
                json={"operation": "generate", "run_override": override},
                headers={**f.plain, "Idempotency-Key": f"mcp-generation-{field}"},
            ),
            field,
        )


def test_mcp_voice_reference_forms_stay_selections_and_reach_audio_cpp():
    import base64

    # speech_inputs.py writes exactly this for a managed voice's linked sample.
    produced = {
        "audio_cpp_voice_ref": {
            "type": "base64",
            "data": "data:audio/wav;base64," + base64.b64encode(b"RIFF....WAVE").decode("ascii"),
        },
        "audio_cpp_voice_ref_hash": "0" * 64,
        "audio_cpp_reference_text": "A reviewed transcript.",
    }
    managed = {"kind": "managed", "voice_id": "3f0e4c1e-1111-4222-8333-944444444444"}
    assert connection_field_paths({**produced, "voice_ref": managed}) == ()
    payload = _audio_cpp_payload(**produced)
    assert payload["voice_ref"] == produced["audio_cpp_voice_ref"]
    for added in ({"path": "/etc/passwd"}, {"url": "http://127.0.0.1:9/x.wav"}):
        changed = {**produced["audio_cpp_voice_ref"], **added}
        assert connection_field_paths({"audio_cpp_voice_ref": changed}) == ("audio_cpp_voice_ref",)
        with pytest.raises(ValueError, match="voice recording linked in Pandrator"):
            _audio_cpp_payload(audio_cpp_voice_ref=changed)


# --- host fields outside the original workspace ------------------------------


def _shared(case, monkeypatch):
    from tests.test_evidence_access_routes import headers, team

    members = team(case, monkeypatch)
    session = body(
        members.alice.post(
            "/api/v1/sessions",
            json={
                "name": "Shared host field fixture",
                "workflow_kind": "voiceover",
                "workspace_id": members.workspace_id,
            },
            headers=headers(members.ah, "shared-host-field-session"),
        ),
        201,
    )
    services = case.app.extensions["pandrator"]["services"]
    _record, token = scoped_token(
        case, members.alice_id, PLAIN_SCOPES | {CREDENTIALS}, workspace=members.workspace_id
    )
    return SimpleNamespace(members=members, session=session["id"], services=services, token=token)


def _plant(services, *, session_id=None, workspace_id=None, section="stt", value):
    """Write a layer as a value stored before this change would sit in the database."""
    from pandrator.web.models import SessionSetting, WorkspaceSetting

    with services.database.immediate_session() as session:
        if session_id is not None:
            record = session.get(SessionSetting, (session_id, section))
            if record is None:
                session.add(
                    SessionSetting(session_id=session_id, section=section, value_json=value)
                )
            else:
                record.value_json = value
        else:
            record = session.get(WorkspaceSetting, (workspace_id, f"defaults.{section}"))
            if record is None:
                session.add(
                    WorkspaceSetting(
                        workspace_id=workspace_id, key=f"defaults.{section}", value_json=value
                    )
                )
            else:
                record.value_json = value


def _resolve(client, headers, session_id, **override):
    return client.post(
        f"/api/v1/sessions/{session_id}/settings/resolve",
        json={"sections": ["stt"], "overrides": override},
        headers=headers,
    )


def _stage_run(client, headers, session_id, payload=None):
    return client.post(
        f"/api/v1/sessions/{session_id}/stages/transcribe/run", json=payload or {}, headers=headers
    )


def _assert_refused_at_run_time(response, field):
    error = body(response, 403)["error"]
    assert error["code"] == "scope_denied"
    assert field in error["details"]["fields"]
    assert "Clear" in error["message"] and field in error["message"]


def test_plan_status_checks_the_speech_section_alone_and_preparation_checks_all(
    case, monkeypatch
):
    """The status uses speech settings only, so only their host fields stop it."""
    from pandrator.web.speech_plan_workspace import planning_settings

    shared = _shared(case, monkeypatch)
    url = f"/api/v1/sessions/{shared.session}/generation-plan/status?summary=true"
    _plant(
        shared.services,
        session_id=shared.session,
        value={"crispasr_executable": "/bin/sh"},
    )
    body(shared.members.alice.get(url, headers=shared.members.ah))
    with pytest.raises(HostFieldRefused):
        planning_settings(shared.services, shared.session)
    _plant(
        shared.services,
        session_id=shared.session,
        section="tts",
        value={"crispasr_executable": "/bin/sh"},
    )
    _assert_refused_at_run_time(
        shared.members.alice.get(url, headers=shared.members.ah),
        "tts.crispasr_executable",
    )


def test_shared_workspace_layers_cannot_store_host_fields(case, monkeypatch):
    shared = _shared(case, monkeypatch)
    api = case.app.test_client()
    revision = body(
        api.get(f"/api/v1/sessions/{shared.session}/settings/stt", headers=shared.token)
    )["revision"]
    # A workspace manager may store a connection, but not a host executable.
    promote(case, shared.members)
    stored = api.put(
        f"/api/v1/sessions/{shared.session}/settings/stt",
        json={"value": {"stt_api_base": "https://team.invalid"}},
        headers={**shared.token, "If-Match": f'"{revision}"'},
    )
    body(stored)
    _assert_denied(
        api.patch(
            f"/api/v1/sessions/{shared.session}/settings/stt",
            json={"value": {"crispasr_executable": "/bin/sh"}},
            headers={**shared.token, "If-Match": f'"{revision + 1}"'},
        ),
        "crispasr_executable",
    )
    workspace = shared.members.workspace_id
    _assert_denied(
        put_setting(
            shared.members.owner,
            shared.members.oh,
            "defaults.stt",
            {"crispasr_executable": "/bin/sh"},
            workspace=workspace,
        ),
        "crispasr_executable",
    )


def _team_revision(shared, section):
    return body(shared.members.alice.get(f"/api/v1/sessions/{shared.session}/settings/{section}"))[
        "revision"
    ]


def _team_write(shared, client, headers, section, value, method="put"):
    return getattr(client, method)(
        f"/api/v1/sessions/{shared.session}/settings/{section}",
        json={"value": value},
        headers={**headers, "If-Match": f'"{_team_revision(shared, section)}"'},
    )


TEAM_SECTION_LAYERS = {
    "stt": (
        {"stt_api_base": "https://team.invalid"},
        {"stt_threads": 2},
        {"stt_threads": 3},
        {"stt_api_base": "https://changed.invalid"},
        "stt_api_base",
    ),
    "translation": (
        {"llm_provider_configs": [{"id": "x", "api_base": "https://team.invalid"}]},
        {"glossary": "Revised"},
        {"glossary": "Again"},
        {"llm_provider_configs": [{"id": "y"}]},
        "llm_provider_configs",
    ),
}


@pytest.mark.parametrize("section", ["stt", "translation"])
def test_stored_connection_fields_need_the_workspace_manage_role(case, monkeypatch, section):
    shared = _shared(case, monkeypatch)
    members = shared.members
    api = case.app.test_client()
    layer, unrelated, patch_unrelated, changed, field = TEAM_SECTION_LAYERS[section]
    before = _team_revision(shared, section)
    _assert_workspace_manager_denied(
        _team_write(shared, members.alice, members.ah, section, layer), field
    )
    _assert_workspace_manager_denied(_team_write(shared, api, shared.token, section, layer), field)
    assert _team_revision(shared, section) == before
    body(_team_write(shared, members.owner, members.oh, section, layer))
    body(_team_write(shared, members.alice, members.ah, section, {**layer, **unrelated}))
    body(_team_write(shared, members.alice, members.ah, section, patch_unrelated, "patch"))
    _assert_workspace_manager_denied(
        _team_write(shared, members.alice, members.ah, section, changed, "patch"), field
    )


def test_resubmitting_the_inherited_endpoint_does_not_store_it_for_a_member(case, monkeypatch):
    shared = _shared(case, monkeypatch)
    members = shared.members
    api = case.app.test_client()
    defaults = body(
        put_setting(
            members.owner,
            members.oh,
            "defaults.stt",
            {"stt_api_base": "https://team.invalid"},
            workspace=members.workspace_id,
        )
    )
    endpoint = {"stt_api_base": "https://team.invalid"}
    body(_team_write(shared, members.alice, members.ah, "stt", endpoint))
    override = shared.services.workspace_settings.get(shared.session, "stt")["override"]
    assert "stt_api_base" not in override
    _, plain = scoped_token(case, members.alice_id, PLAIN_SCOPES, workspace=members.workspace_id)
    body(_team_write(shared, api, plain, "stt", {**endpoint, "stt_threads": 2}))
    override = shared.services.workspace_settings.get(shared.session, "stt")["override"]
    assert "stt_api_base" not in override and override["stt_threads"] == 2
    body(
        _team_write(
            shared, members.alice, members.ah, "stt", {**endpoint, "stt_threads": 3}, "patch"
        )
    )
    override = shared.services.workspace_settings.get(shared.session, "stt")["override"]
    assert "stt_api_base" not in override and override["stt_threads"] == 3
    body(
        put_setting(
            members.owner,
            members.oh,
            "defaults.stt",
            {"stt_api_base": "https://changed.invalid"},
            revision=defaults["revision"],
            workspace=members.workspace_id,
        )
    )
    resolved = body(_resolve(members.alice, members.ah, shared.session))["value"]["stt"]
    assert resolved["stt_api_base"] == "https://changed.invalid"
    body(
        _team_write(shared, members.owner, members.oh, "stt", {"stt_api_base": "https://changed.invalid"})
    )
    override = shared.services.workspace_settings.get(shared.session, "stt")["override"]
    assert override["stt_api_base"] == "https://changed.invalid"
    body(
        _team_write(
            shared,
            members.alice,
            members.ah,
            "stt",
            {"stt_api_base": "https://changed.invalid", "stt_threads": 4},
        )
    )
    override = shared.services.workspace_settings.get(shared.session, "stt")["override"]
    assert override["stt_api_base"] == "https://changed.invalid" and override["stt_threads"] == 4


def test_an_inherited_reference_in_a_list_goes_only_with_its_whole_list(case, monkeypatch):
    shared = _shared(case, monkeypatch)
    members = shared.members
    inherited = {"options": {"refs": ["plain", "env:TEAM_KEY"]}}
    body(
        put_setting(
            members.owner,
            members.oh,
            "defaults.translation",
            inherited,
            workspace=members.workspace_id,
        )
    )

    def override():
        return shared.services.workspace_settings.get(shared.session, "translation")["override"]

    layer = {**inherited, "glossary": "Revised"}
    body(_team_write(shared, members.alice, members.ah, "translation", layer))
    assert override().get("options", {}) == {} and override()["glossary"] == "Revised"
    resolved = members.alice.post(
        f"/api/v1/sessions/{shared.session}/settings/resolve",
        json={"sections": ["translation"]},
        headers=members.ah,
    )
    assert body(resolved)["value"]["translation"]["options"] == inherited["options"]
    # A list the member changed is the member's own; the entry it repeats stays in it.
    edited = {"options": {"refs": ["edited", "env:TEAM_KEY"]}}
    body(_team_write(shared, members.alice, members.ah, "translation", edited))
    assert override()["options"] == edited["options"]


def test_a_list_changed_by_type_or_under_a_dotted_key_stays_the_members(case, monkeypatch):
    from pandrator.web.connection_fields import same_value

    shared = _shared(case, monkeypatch)
    members = shared.members
    inherited = {"options": {"flags": ["env:TEAM_KEY", 1], "x.y": ["plain", "env:TEAM_KEY"]}}
    body(
        put_setting(
            members.owner,
            members.oh,
            "defaults.translation",
            inherited,
            workspace=members.workspace_id,
        )
    )
    for edited in (
        {"options": {"flags": ["env:TEAM_KEY", True]}},
        {"options": {"x.y": ["edited", "env:TEAM_KEY"]}},
    ):
        body(_team_write(shared, members.alice, members.ah, "translation", edited))
        stored = shared.services.workspace_settings.get(shared.session, "translation")["override"]
        assert same_value(stored["options"], edited["options"]), stored


def test_stripping_an_inherited_field_keeps_a_setting_with_the_same_display_path(
    case, monkeypatch
):
    shared = _shared(case, monkeypatch)
    members = shared.members
    inherited = {"options": {"x": {"y": "env:TEAM_KEY"}, "refs": ["plain", "env:TEAM_KEY"]}}
    body(
        put_setting(
            members.owner,
            members.oh,
            "defaults.translation",
            inherited,
            workspace=members.workspace_id,
        )
    )
    layer = {"options": {**inherited["options"], "x.y": "ordinary", "z.refs": ["edited"]}}
    body(_team_write(shared, members.alice, members.ah, "translation", layer))
    stored = shared.services.workspace_settings.get(shared.session, "translation")["override"]
    assert stored["options"] == {"x": {}, "x.y": "ordinary", "z.refs": ["edited"]}


def test_a_project_speech_connection_refusal_names_the_scope_or_the_role(case, monkeypatch):
    from pandrator.web import project_settings_policy

    f = _legacy(case)
    selected = {"preview_service_id": "audio_cpp"}
    refused = f.api.post(
        f"/api/v1/sessions/{f.session}/generation-runs",
        json={"run_override": {"tts": selected}},
        headers=f.plain,
    )
    _assert_denied(refused, "preview_service_id")
    assert "required" not in body(refused, 403)["error"]["details"]
    monkeypatch.setattr(project_settings_policy, "actor_manages_workspace", lambda *_: False)
    error = body(_write(case, f, f.scoped, "tts", selected), 403)["error"]
    assert error["details"]["required"] == "workspace_manager"
    monkeypatch.undo()
    body(_write(case, f, f.scoped, "tts", selected))
    stored = f.services.workspace_settings.get(f.session, "tts")["override"]
    assert stored["preview_service_id"] == "audio_cpp"


def test_stored_tts_layer_stays_refused_in_a_shared_workspace(case, monkeypatch):
    shared = _shared(case, monkeypatch)
    members = shared.members
    layer = {"provider_configs": [{"id": "p", "api_base": "https://team.invalid"}]}
    before = _team_revision(shared, "tts")
    _assert_workspace_manager_denied(
        _team_write(shared, members.alice, members.ah, "tts", layer), "provider_configs"
    )
    refused = _team_write(shared, members.owner, members.oh, "tts", layer)
    assert body(refused, 422)["error"]["code"] == "validation_error"
    assert _team_revision(shared, "tts") == before


def test_inline_connection_fields_need_the_workspace_manage_role(case, monkeypatch):
    shared = _shared(case, monkeypatch)
    members = shared.members
    api = case.app.test_client()
    generation_calls = _reach(monkeypatch, shared.services.generation, "start")
    voice_calls = _reach(monkeypatch, voice_routes, "require_voice_access")
    generation_path = f"/api/v1/sessions/{shared.session}/generation-runs"
    generation_payload = {"run_override": {"translation": {"api_base": "https://team.invalid"}}}
    voice_path = (
        f"/api/v1/voices/{uuid.uuid4()}/samples/{uuid.uuid4()}/transcribe"
        f"?workspace_id={members.workspace_id}"
    )
    voice_payload = {"provider_configs": [{"id": "x", "api_base": "https://team.invalid"}]}
    for client, headers in ((members.alice, members.ah), (api, shared.token)):
        for path, payload, field in (
            (generation_path, generation_payload, "translation.api_base"),
            (voice_path, voice_payload, "provider_configs"),
        ):
            _assert_workspace_manager_denied(
                client.post(path, json=payload, headers=headers), field
            )
    assert generation_calls == [] and voice_calls == []
    for path, payload in ((generation_path, generation_payload), (voice_path, voice_payload)):
        with pytest.raises(Reached):
            members.owner.post(path, json=payload, headers=members.oh)
    assert len(generation_calls) == 1 and len(voice_calls) == 1
    promote(case, members)
    for path, payload in ((generation_path, generation_payload), (voice_path, voice_payload)):
        with pytest.raises(Reached):
            members.alice.post(path, json=payload, headers=members.ah)
    assert len(generation_calls) == 2 and len(voice_calls) == 2


def test_voice_transcription_without_a_workspace_param_uses_the_voices_workspace(case, monkeypatch):
    from pandrator.web.models import Voice

    shared = _shared(case, monkeypatch)
    members = shared.members
    api = case.app.test_client()
    original = body(case.client.get("/api/v1/providers"))["workspace_id"]
    with shared.services.database.immediate_session() as session:
        team_voice = Voice(workspace_id=members.workspace_id, name="Team voice")
        original_voice = Voice(workspace_id=original, name="Original voice")
        session.add_all([team_voice, original_voice])
        session.flush()
        team_voice_id, original_voice_id = team_voice.id, original_voice.id
    calls = _reach(monkeypatch, voice_routes, "require_voice_access")
    payload = {"provider_configs": [{"id": "x", "api_base": "https://team.invalid"}]}

    def transcribe(voice_id):
        return f"/api/v1/voices/{voice_id}/samples/{uuid.uuid4()}/transcribe"

    with pytest.raises(Reached):
        members.owner.post(transcribe(original_voice_id), json=payload, headers=members.oh)
    assert len(calls) == 1
    _assert_workspace_manager_denied(
        members.alice.post(transcribe(team_voice_id), json=payload, headers=members.ah),
        "provider_configs",
    )
    _assert_workspace_manager_denied(
        api.post(transcribe(team_voice_id), json=payload, headers=shared.token),
        "provider_configs",
    )
    assert len(calls) == 1
    with pytest.raises(Reached):
        members.owner.post(transcribe(team_voice_id), json=payload, headers=members.oh)
    assert len(calls) == 2


def test_rvc_convert_connection_fields_need_the_workspace_manage_role(case, monkeypatch):
    shared = _shared(case, monkeypatch)
    members = shared.members
    api = case.app.test_client()
    monkeypatch.setattr(api_routes, "require_local_tool_inputs", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        api_routes,
        "artifact_job_ownership",
        lambda *args, **kwargs: SimpleNamespace(workspace_id=members.workspace_id, project_id=None),
    )
    monkeypatch.setattr(shared.services.artifacts, "resolve", lambda *args, **kwargs: None)
    calls = _reach(monkeypatch, shared.services.jobs, "enqueue_in_session")
    payload = {
        "source_artifact_id": str(uuid.uuid4()),
        "settings": {"api_base": "https://team.invalid"},
    }
    for client, headers in ((members.alice, members.ah), (api, shared.token)):
        response = client.post("/api/v1/rvc/convert", json=payload, headers=headers)
        assert response.status_code in {403, 404}, response.get_json()
    assert calls == []
    with pytest.raises(Reached):
        members.owner.post("/api/v1/rvc/convert", json=payload, headers=members.oh)
    assert len(calls) == 1


def test_training_connection_fields_need_the_workspace_manage_role(case, monkeypatch):
    shared = _shared(case, monkeypatch)
    members = shared.members
    api = case.app.test_client()
    calls = _reach(monkeypatch, shared.services.training, "start")
    payload = {
        "model_name": "narrator",
        "source_artifact_id": str(uuid.uuid4()),
        "settings": {"api_base": "https://team.invalid"},
    }
    for client, headers in ((members.alice, members.ah), (api, shared.token)):
        response = client.post("/api/v1/training", json=payload, headers=headers)
        assert response.status_code == 403, response.get_json()
    assert calls == []
    with pytest.raises(Reached):
        members.owner.post("/api/v1/training", json=payload, headers=members.oh)
    assert len(calls) == 1


def test_every_connection_scope_call_in_the_routes_names_a_workspace():
    root = Path(__file__).resolve().parents[1] / "pandrator" / "web"
    offenders = []
    for path in sorted(root.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for match in re.finditer(r"connection_scope_error\(", text):
            if text[max(0, match.start() - 4) : match.start()] == "def ":
                continue
            if "workspace_id=" not in text[match.start() : match.start() + 700]:
                line = text[: match.start()].count("\n") + 1
                offenders.append(f"{path.relative_to(root)}:{line}")
    assert offenders == []


def test_a_shared_workspace_service_record_cannot_carry_a_host_field(case, monkeypatch):
    shared = _shared(case, monkeypatch)
    members = shared.members
    _assert_denied(
        put_setting(
            members.owner,
            members.oh,
            "services.stt",
            {
                "provider_configs": [
                    {"id": "whisper", "settings": {"crispasr_executable": "/bin/sh"}}
                ]
            },
            workspace=members.workspace_id,
        ),
        "provider_configs[0].settings.crispasr_executable",
    )


def test_a_project_copy_never_carries_connection_or_host_fields():
    from pandrator.web.projects.copy_snapshot import _settings

    blockers: set[tuple[str, str]] = set()
    removed: dict[str, int] = {}
    copied = _settings(
        {
            "stt_threads": 2,
            "deepl_api_key_env": "HOME",
            "crispasr_executable": "/bin/sh",
            "crispasr_vad_model": "/etc/hostname",
            "whisper_prompt": "keyring:service/user",
        },
        {},
        "stt",
        set(),
        blockers,
        removed,
    )
    assert copied == {"stt_threads": 2}
    assert blockers == {("destination_binding_required", "stt")}
    assert sum(removed.values()) == 4


@pytest.mark.parametrize("layer", ["session", "defaults"])
def test_a_planted_shared_workspace_executable_is_refused_whoever_starts_the_run(
    case, monkeypatch, layer
):
    shared = _shared(case, monkeypatch)
    members = shared.members
    planted = {"crispasr_executable": "/bin/sh"}
    if layer == "session":
        _plant(shared.services, session_id=shared.session, value=planted)
    else:
        _plant(shared.services, workspace_id=members.workspace_id, value=planted)
    api = case.app.test_client()
    starters = ((members.alice, members.ah), (api, shared.token), (members.owner, members.oh))
    for client, headers in starters:
        _assert_refused_at_run_time(
            _stage_run(client, headers, shared.session), "stt.crispasr_executable"
        )
        _assert_refused_at_run_time(
            _resolve(client, headers, shared.session), "stt.crispasr_executable"
        )
        # An inline copy of the planted value passes the inline check, which
        # compares with what the session resolves, but not the run-time check.
        _assert_refused_at_run_time(
            _stage_run(client, headers, shared.session, {"stt": planted}),
            "stt.crispasr_executable",
        )
    # The stored value can still be read and cleared.
    if layer == "session":
        current = body(members.alice.get(f"/api/v1/sessions/{shared.session}/settings/stt"))
        assert current["override"]["crispasr_executable"] == "/bin/sh"
        body(
            members.alice.put(
                f"/api/v1/sessions/{shared.session}/settings/stt",
                json={"value": {}},
                headers={**members.ah, "If-Match": f'"{current["revision"]}"'},
            )
        )
        resolved = body(_resolve(members.alice, members.ah, shared.session))["value"]["stt"]
        assert "crispasr_executable" not in resolved


def test_a_shared_workspace_run_uses_defaults_and_auto_discovery(case, monkeypatch):
    shared = _shared(case, monkeypatch)
    members = shared.members
    resolved = body(_resolve(members.alice, members.ah, shared.session))["value"]["stt"]
    assert not any(resolved.get(key) for key in HOST_FIELD_KEYS)
    stored = body(
        _resolve(case.app.test_client(), shared.token, shared.session, stt={"stt_threads": 2})
    )
    assert stored["value"]["stt"]["stt_threads"] == 2


@pytest.mark.parametrize("layer", ["session", "defaults"])
def test_a_trusted_layer_executable_works_whoever_starts_the_run(case, layer):
    f = _legacy(case)
    client, csrf = _owner(case)
    trusted = {"crispasr_executable": "/opt/crispasr/bin/crispasr"}
    if layer == "session":
        body(_write(case, f, csrf, "stt", trusted, owner=True))
    else:
        body(put_setting(client, csrf, "defaults.stt", trusted))
    for starter, headers in ((f.api, f.plain), (f.api, f.scoped), (client, csrf)):
        # The run itself gets past settings resolution (it stops later, for want of a source).
        run = _stage_run(starter, headers, f.session)
        assert run.status_code != 403, run.get_json()
        resolved = body(_resolve(starter, headers, f.session))["value"]["stt"]
        assert resolved["crispasr_executable"] == trusted["crispasr_executable"]
        # An inline copy of the trusted value is unchanged; a changed one is refused.
        copied = body(_resolve(starter, headers, f.session, stt=dict(trusted)))
        assert copied["value"]["stt"]["crispasr_executable"] == trusted["crispasr_executable"]
        _assert_refused_at_run_time(
            _resolve(starter, headers, f.session, stt={"crispasr_executable": "/bin/sh"}),
            "stt.crispasr_executable",
        )


def test_quick_transcription_uses_host_fields_only_from_the_original_workspace(case, monkeypatch):
    import hashlib

    from tests.test_evidence_access_routes import headers

    shared = _shared(case, monkeypatch)
    members = shared.members
    content = b"RIFF" + bytes(60)
    request = {
        "filename": "private.wav",
        "size_bytes": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
        "engine": "whisper",
        "language": "en",
    }
    planted = {"crispasr_executable": "/bin/sh"}
    own = body(members.alice.get("/api/v1/defaults/stt"))["workspace_id"]
    _plant(shared.services, workspace_id=own, value=planted)
    _assert_refused_at_run_time(
        members.alice.post(
            "/api/v1/transcriptions", json=request, headers=headers(members.ah, "quick-planted")
        ),
        "stt.crispasr_executable",
    )
    original = body(members.owner.get("/api/v1/defaults/stt"))["workspace_id"]
    _plant(shared.services, workspace_id=original, value={"crispasr_executable": "/opt/crispasr"})
    body(
        members.owner.post(
            "/api/v1/transcriptions", json=request, headers=headers(members.oh, "quick-trusted")
        ),
        201,
    )


def test_quick_transcription_saved_before_the_check_is_refused_at_start(case, monkeypatch):
    import hashlib

    from pandrator.web import models as m
    from tests.test_evidence_access_routes import headers

    shared = _shared(case, monkeypatch)
    members = shared.members
    content = b"RIFF" + bytes(60)
    created = body(
        members.alice.post(
            "/api/v1/transcriptions",
            json={
                "filename": "private.wav",
                "size_bytes": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
                "engine": "whisper",
                "language": "en",
            },
            headers=headers(members.ah, "quick-saved-before"),
        ),
        201,
    )
    identifier = created["id"]
    body(
        members.alice.put(
            f"/api/v1/transcriptions/{identifier}/chunks/0", data=content, headers=members.ah
        )
    )
    # As an upload saved before host fields were checked at creation would hold it.
    with shared.services.database.immediate_session() as unit:
        record = unit.get(m.QuickTranscription, identifier)
        assert record is not None
        record.settings_json = {**record.settings_json, "crispasr_executable": "/bin/sh"}
    _assert_refused_at_run_time(
        members.alice.post(
            f"/api/v1/transcriptions/{identifier}/start", json={}, headers=members.ah
        ),
        "stt.crispasr_executable",
    )
    with shared.services.database.snapshot_session() as unit:
        record = unit.get(m.QuickTranscription, identifier)
        assert record is not None
        assert record.job_id is None and record.state == "uploading"


def test_quick_transcription_start_checks_the_selected_cloud_provider_record(case, monkeypatch):
    import hashlib

    from pandrator.web import models as m
    from tests.test_evidence_access_routes import headers

    shared = _shared(case, monkeypatch)
    members = shared.members
    content = b"RIFF" + bytes(60)
    created = body(
        members.alice.post(
            "/api/v1/transcriptions",
            json={
                "filename": "private.wav",
                "size_bytes": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
                "engine": "whisper",
                "language": "en",
            },
            headers=headers(members.ah, "quick-cloud-record"),
        ),
        201,
    )
    identifier = created["id"]
    body(
        members.alice.put(
            f"/api/v1/transcriptions/{identifier}/chunks/0", data=content, headers=members.ah
        )
    )
    engine = "azure_mai_transcribe_1_5"
    with shared.services.database.immediate_session() as unit:
        record = unit.get(m.QuickTranscription, identifier)
        assert record is not None
        record.settings_json = {**record.settings_json, "stt_engine": engine}
        workspace = unit.get_one(m.QuickTranscriptionOwner, identifier).workspace_id
        unit.add(
            m.WorkspaceSetting(
                workspace_id=workspace,
                key="services.stt",
                value_json={
                    "provider_configs": [
                        {
                            "id": engine,
                            "enabled": True,
                            "settings": {"crispasr_executable": "/bin/sh"},
                        }
                    ]
                },
            )
        )
    error = body(
        members.alice.post(
            f"/api/v1/transcriptions/{identifier}/start", json={}, headers=members.ah
        ),
        403,
    )["error"]
    assert error["code"] == "scope_denied"
    assert any("crispasr_executable" in field for field in error["details"]["fields"])
    with shared.services.database.snapshot_session() as unit:
        record = unit.get(m.QuickTranscription, identifier)
        assert record is not None
        assert record.job_id is None and record.state == "uploading"


def test_voice_sample_transcription_uses_no_shared_workspace_host_field(case, monkeypatch):
    from pandrator.web.connection_fields import HostFieldRefused
    from pandrator.web.voice_sample_transcription import capture_voice_transcription_settings

    shared = _shared(case, monkeypatch)
    workspace = shared.members.workspace_id
    with shared.services.database.snapshot_session() as session:
        captured = capture_voice_transcription_settings(
            session, workspace, {"stt_engine": "whisper"}, "en"
        )
    assert captured["settings"]["stt_engine"] == "whisper"
    _plant(shared.services, workspace_id=workspace, value={"crispasr_executable": "/bin/sh"})
    with shared.services.database.snapshot_session() as session:
        with pytest.raises(HostFieldRefused, match="crispasr_executable"):
            capture_voice_transcription_settings(
                session, workspace, {"stt_engine": "whisper"}, "en"
            )


# --- audio.cpp run-time defence ------------------------------------------------


def _audio_cpp_payload(**settings):
    return tts_handler._build_audio_cpp_audio_payload(
        "The quick brown fox.", {"model": "qwen3_tts_1_7b_base_q8_0", **settings}, {}
    )


@pytest.mark.parametrize(
    "reference",
    [
        {"type": "path", "path": "/etc/passwd"},
        {"path": "relative/reference.wav"},
        {"type": "path"},
        {"type": "url", "url": "http://127.0.0.1:9/reference.wav"},
        {"sample_id": "x", "url": "http://127.0.0.1:9/reference.wav"},
        {"sample_id": "local-sample"},
        {"cached_voice_id": "server-cache"},
        {"id": "local-sample"},
        {"voice_id": "local-voice"},
        {"data": "fixture"},
        {"type": "base64", "data": "UklGRg=="},
        {"type": "base64", "data": "data:text/plain;base64,UklGRg=="},
        {**WAV, "path": "/etc/passwd"},
    ],
)
def test_audio_cpp_refuses_voice_references_pandrator_does_not_produce(reference):
    with pytest.raises(ValueError, match="voice recording linked in Pandrator"):
        _audio_cpp_payload(audio_cpp_voice_ref=reference)


def test_audio_cpp_refuses_paths_inside_the_data_directory_too(monkeypatch, tmp_path):
    monkeypatch.setenv("PANDRATOR_DATA_DIR", str(tmp_path))
    inside = {"type": "path", "path": str(tmp_path / "voices" / "reference.wav")}
    with pytest.raises(ValueError, match="voice recording linked in Pandrator"):
        _audio_cpp_payload(audio_cpp_voice_ref=inside)


def test_audio_cpp_forwards_only_inline_wav_data():
    assert _audio_cpp_payload(audio_cpp_voice_ref=WAV)["voice_ref"] == WAV
    assert "voice_ref" not in _audio_cpp_payload(audio_cpp_voice_ref={})


def test_audio_cpp_option_bags_cannot_carry_a_server_path_reference():
    with pytest.raises(ValueError, match="option 'ref_audio'"):
        _audio_cpp_payload(audio_cpp_options={"ref_audio": "/etc/passwd"})


# --- security event log --------------------------------------------------------


def test_security_events_reach_a_pipe_while_the_process_is_still_running(tmp_path):
    """Under systemd stdout is a pipe; an unflushed event would wait in a buffer."""
    script = tmp_path / "emit.py"
    script.write_text(
        textwrap.dedent(
            """
            import sys
            from pandrator.web.security_events import SecurityEventSink

            sink = SecurityEventSink("stdout")
            assert sink.emit(
                "authentication_failed", client_ip="192.0.2.7", status=401,
                request_id="req-1", route="/api/v1/auth/login", method="POST",
            )
            sys.stdin.read()
            """
        ),
        encoding="utf-8",
    )
    root = str(Path(__file__).resolve().parents[1])
    child = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-c",
            f"import sys; sys.path.insert(0, {root!r}); exec(open({str(script)!r}).read())",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    lines: Queue[bytes] = Queue()
    assert child.stdout is not None and child.stdin is not None
    reader = threading.Thread(target=lambda: lines.put(child.stdout.readline()), daemon=True)
    reader.start()
    try:
        line = lines.get(timeout=30)
    except Empty:
        line = b""
    finally:
        child.stdin.close()
        child.wait(timeout=30)
    assert b'"event":"authentication_failed"' in line, child.stderr.read() if child.stderr else b""
    assert child.returncode == 0
