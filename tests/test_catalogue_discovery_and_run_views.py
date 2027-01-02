"""Native discovery retention and opt-in generation response projections."""

import threading
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import event, func, select

from pandrator.logic import tts_handler
from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.accounts.identity import initial_personal_workspace
from pandrator.web.api import create_app
from pandrator.web.db.models import Artifact, GenerationRun, WorkspaceSetting
from pandrator.web.providers.tts_catalogue_service import TtsCatalogueService
from pandrator.web.providers.tts_provider_contracts import TtsHealth, TtsProviderError
from pandrator.web.voices.voice_catalog import (
    VoiceCatalogQuery,
    catalog_entries,
    model_modes,
    query_catalog,
)
from pandrator_mcp.schemas import ListGenerationRunsInput
from pandrator_mcp.tools.e2e import list_generation_runs
from tests.web_test_support import prepare_web_test_data_root

BREEZE = "breeze_tts_2_q8_0"


@pytest.fixture
def app_case(tmp_path, monkeypatch):
    prepare_web_test_data_root(tmp_path)
    bootstrap = BootstrapTokenStore()
    app = create_app(data_root=tmp_path, testing=True, bootstrap_tokens=bootstrap)
    client = app.test_client()
    csrf = client.post("/api/v1/auth/bootstrap", json={"token": bootstrap.issue()}).get_json()[
        "csrf_token"
    ]
    services = app.extensions["pandrator"]
    services["tts_catalogue"].manager_bridge.descriptor_path = None
    monkeypatch.setattr(
        services["tts_catalogue"].manager_bridge,
        "inventory",
        lambda: {"components": [], "services": []},
    )
    yield client, {"X-CSRF-Token": csrf}, services
    services["tts_catalogue"].close()
    services["tts_catalogue"].providers.close()
    services["database"].dispose()


def configure_old_native(services, model="old_model", *, voices=()):
    config = {
        "id": "audio_cpp",
        "adapter": "audio_cpp",
        "connection_mode": "external",
        "api_base": "http://native.invalid:8060",
        "models": [model],
        "model_catalog": [{"id": model}],
        "default_model": model,
    }
    if voices:
        config["voices"] = list(voices)
        config["voice_catalogues"] = {model: list(voices)}
    with services["database"].session() as session:
        workspace_id = initial_personal_workspace(session).id
        row = session.get(WorkspaceSetting, (workspace_id, "services.tts"))
        value = {"provider_configs": [config]}
        if row is None:
            session.add(
                WorkspaceSetting(
                    workspace_id=workspace_id,
                    key="services.tts",
                    value_json=value,
                    revision=1,
                )
            )
        else:
            row.value_json = value
    return value


def test_native_discovery_survives_read_failure_expiry_and_config_changes(app_case, monkeypatch):
    client, _headers, services = app_case
    config = configure_old_native(services)
    catalogue = services["tts_catalogue"]
    clock = [100.0]
    monkeypatch.setattr("pandrator.web.providers.tts_catalogue_service.monotonic", lambda: clock[0])
    monkeypatch.setattr(catalogue.providers, "health", lambda _service: TtsHealth(True, True))
    models = Mock(return_value=[{"id": BREEZE, "task": "vdes", "loaded": False}])
    monkeypatch.setattr(tts_handler, "get_audio_cpp_model_catalog", models)
    monkeypatch.setattr(tts_handler, "get_audio_cpp_voice_catalog", lambda *_args, **_kwargs: [])

    initial, _ = catalogue.snapshot(service_ids=["audio_cpp"], include_profiles=False)
    assert BREEZE not in initial["services"][0]["models"]
    assert initial["services"][0]["catalogue"] == {
        "source": "configured",
        "scope": "service",
        "service_id": "audio_cpp",
        "checked_at": None,
        "complete": False,
        "error": None,
    }
    refreshed, _ = catalogue.snapshot(
        refresh=True, service_ids=["audio_cpp"], include_profiles=False
    )
    native = refreshed["services"][0]
    assert native["models"] == [BREEZE]
    provenance = native["catalogue"]
    assert provenance["source"] == "runtime"
    assert provenance["complete"] is True
    assert provenance["error"] is None
    assert datetime.fromisoformat(provenance["checked_at"]).utcoffset() == timedelta(0)
    assert native["model_catalog"][0]["loaded"] is False
    native_mode = model_modes(native, native["model_catalog"][0])

    for _ in range(2):
        capabilities = client.get(
            f"/api/v1/voice-catalog/capabilities?service_id=AUDIO_CPP&model={BREEZE.upper()}"
        ).get_json()
        assert len(capabilities["models"]) == 1
        assert capabilities["models"][0]["model"] == BREEZE
        assert capabilities["models"][0]["listed"] is True
        assert capabilities["models"][0]["modes"] == native_mode
    assert models.call_count == 1  # Reads never rediscover the provider.
    assert client.get("/api/v1/voice-catalog/capabilities?model=unknown").get_json()["models"] == []
    compact, _ = catalogue.snapshot(view="compact", service_ids=["audio_cpp"])
    assert compact["services"][0]["models"] == [BREEZE]
    assert compact["services"][0]["catalogue"] == {**provenance, "source": "cache"}
    assert "loaded" not in compact["services"][0]["model_catalog"][0]

    def fail(_service, **_kwargs):
        raise TtsProviderError("audio_cpp", "catalogue", "Native catalogue failed", retryable=True)

    monkeypatch.setattr(catalogue.providers, "enrich_catalog", fail)
    clock[0] = 150.0
    failed, _ = catalogue.snapshot(refresh=True, service_ids=["audio_cpp"], include_profiles=False)
    assert failed["services"][0]["models"] == [BREEZE]
    assert failed["services"][0]["available"] is True
    assert "Native catalogue failed" in failed["services"][0]["catalogue"]["error"]
    assert failed["services"][0]["catalogue"]["complete"] is False
    assert len(catalogue._native_discovery) == 1
    read, _ = catalogue.snapshot(service_ids=["audio_cpp"], include_profiles=False)
    assert read["services"][0]["model_catalog"][0]["loaded"] is False
    assert read["services"][0]["catalogue"]["complete"] is False
    assert "Native catalogue failed" in read["services"][0]["catalogue"]["error"]
    assert read["services"][0]["catalogue"]["checked_at"] == provenance["checked_at"]
    monkeypatch.setattr(
        catalogue.providers, "health", lambda _service: TtsHealth(False, False, "offline")
    )
    offline, _ = catalogue.snapshot(refresh=True, service_ids=["audio_cpp"], include_profiles=False)
    assert offline["services"][0]["models"] == [BREEZE]
    assert offline["services"][0]["available"] is False
    assert offline["services"][0]["online"] is False

    clock[0] = 400.0
    expired, _ = catalogue.snapshot(service_ids=["audio_cpp"], include_profiles=False)
    assert expired["services"][0]["models"] == ["old_model"]
    assert expired["services"][0]["catalogue"]["source"] == "configured"
    assert expired["services"][0]["catalogue"]["checked_at"] is None
    assert expired["services"][0]["catalogue"]["complete"] is False
    assert not catalogue._native_discovery

    monkeypatch.setattr(
        catalogue.providers,
        "enrich_catalog",
        lambda _service, **_kwargs: {
            "models": [BREEZE],
            "model_catalog": [{"id": BREEZE}],
        },
    )
    monkeypatch.setattr(catalogue.providers, "health", lambda _service: TtsHealth(True, True))
    catalogue.snapshot(refresh=True, service_ids=["audio_cpp"], include_profiles=False)
    original_config = deepcopy(config)
    for field, value in (
        ("api_base", "http://other.invalid:8060"),
        ("models", ["different_model"]),
    ):
        config = deepcopy(original_config)
        config["provider_configs"][0][field] = value
        with services["database"].session() as session:
            workspace_id = initial_personal_workspace(session).id
            session.get(WorkspaceSetting, (workspace_id, "services.tts")).value_json = config
        changed, _ = catalogue.snapshot(service_ids=["audio_cpp"], include_profiles=False)
        assert BREEZE not in changed["services"][0]["models"]

    for index in range(70):
        catalogue._retain_native_discovery(
            str(index), {"models": [BREEZE], "model_catalog": [{"id": BREEZE}]}
        )
    assert len(catalogue._native_discovery) == 64


def test_the_list_of_voices_is_put_together_again_for_an_answer_that_came_at_once(
    app_case, monkeypatch
):
    """It came while the list was put together, before anybody waited for it."""
    client, _headers, services = app_case
    catalogue, remembered = services["tts_catalogue"], services["services"].remembered_voices
    monkeypatch.setattr(remembered, "_looks_again", True)
    monkeypatch.setattr(remembered, "_pause_seconds", 0)
    read, lists, thrice = catalogue.internal_catalog, [], threading.Event()

    def put_together(**request):
        lists.append(catalogue.askings_ended)
        if len(lists) == 3:
            thrice.set()
        if len(lists) == 2:
            catalogue.askings_ended += 1
        return read(**request)

    monkeypatch.setattr(catalogue, "internal_catalog", put_together)
    try:
        assert client.get("/api/v1/voice-catalog").status_code == 200
        assert thrice.wait(30)
    finally:
        remembered.close()
    # For the answer, for the look after it, and once more with what came in between.
    assert lists == [0, 0, 1]


@pytest.fixture
def answering(app_case, monkeypatch):
    """A connected speech service with a voice, asked once at the clock's 100."""
    client, headers, services = app_case
    configure_old_native(services, voices=["narrator"])
    catalogue = services["tts_catalogue"]
    clock = [100.0]
    monkeypatch.setattr("pandrator.web.providers.tts_catalogue_service.monotonic", lambda: clock[0])
    state = SimpleNamespace(
        answer=TtsHealth(True, True), held=threading.Event(), asked=threading.Event(), calls=0
    )
    state.held.set()

    def health(_service):
        state.calls += 1
        state.asked.set()
        assert state.held.wait(30)
        return state.answer

    monkeypatch.setattr(catalogue.providers, "health", health)
    monkeypatch.setattr(
        catalogue.providers,
        "enrich_catalog",
        lambda _service, **_kwargs: {
            "models": [BREEZE],
            "model_catalog": [{"id": BREEZE, "voice_mode": "prebuilt"}],
            "voice_catalogues": {BREEZE: ["discovered"]},
        },
    )

    def save(**changes):
        setting = client.get("/api/v1/settings/services.tts").get_json()
        value = deepcopy(setting["value"])
        value["provider_configs"][0].update(changes)
        saved = client.put(
            "/api/v1/settings/services.tts",
            json={"value": value},
            headers={**headers, "If-Match": f'"{setting["revision"]}"'},
        )
        assert saved.status_code == 200, saved.get_json()

    save()
    answer = client.post("/api/v1/services/tts/audio_cpp/refresh", headers=headers)
    assert answer.status_code == 200, answer.get_json()
    state.asked.clear()

    def listed(**query):
        page = client.get(
            "/api/v1/voice-catalog",
            query_string={"kind": "provider", "service_id": "audio_cpp", **query},
        )
        assert page.status_code == 200, page.get_json()
        return {item["id"]: item["compatibility"][0] for item in page.get_json()["items"]}

    def settled():
        for thread in list(getattr(catalogue, "_asking", {}).values()):
            thread.join(30)
            assert not thread.is_alive()

    state.__dict__.update(
        listed=listed, settled=settled, save=save, clock=clock, catalogue=catalogue
    )
    yield state
    state.held.set()
    settled()


def test_a_voice_that_is_ready_stays_ready_while_its_service_is_asked_again(answering):
    assert set(answering.listed(ready_only="true")) == {"discovered"}
    checked_at = answering.listed()["discovered"]["health_checked_at"]
    answering.clock[0] = 220.0
    assert set(answering.listed(ready_only="true")) == {"discovered"}
    assert answering.calls == 1

    # Older than five minutes: the list answers at once, and the service is asked meanwhile.
    answering.held.clear()
    answering.answer = TtsHealth(False, False, "The service was stopped.")
    answering.clock[0] = 400.0
    assert answering.listed(ready_only="true")["discovered"]["health_checked_at"] == checked_at
    assert answering.asked.wait(30)
    assert set(answering.listed(ready_only="true")) == {"discovered"}
    assert answering.calls == 2, "one list after the other asks only once"

    answering.held.set()
    answering.settled()
    assert answering.listed(ready_only="true") == {}
    # That it is not ready is an answer too, and stays known with its reason.
    answering.clock[0] = 699.0
    payload, _revision = answering.catalogue.snapshot(service_ids=["audio_cpp"])
    (service,) = payload["services"]
    assert service["available"] is False
    assert service["availability_reason"] == "The service was stopped."
    assert service["health_checked_at"] > checked_at
    assert answering.calls == 2


def test_a_voice_is_ready_again_after_its_service_is(answering, app_case):
    client, headers, _services = app_case
    answering.answer = TtsHealth(False, False, "The service was stopped.")
    assert client.post("/api/v1/services/tts/audio_cpp/refresh", headers=headers).status_code == 200
    answering.clock[0] = 399.0
    assert answering.listed()["discovered"]["status"] == "unavailable"
    answering.answer = TtsHealth(True, True)
    answering.clock[0] = 400.0
    answering.listed()
    answering.settled()
    assert answering.listed()["discovered"]["status"] == "ready"


def test_a_connection_that_changed_is_neither_ready_nor_asked_again(answering):
    # Which voice speaks a language by default is no part of the connection.
    answering.save(default_voices_by_language={BREEZE: {"en": "discovered"}})
    assert set(answering.listed(ready_only="true")) == {"discovered"}

    answering.held.clear()
    answering.clock[0] = 400.0
    answering.listed()
    assert answering.asked.wait(30)
    answering.save(api_base="http://elsewhere.invalid:8060")
    assert answering.listed(ready_only="true") == {}
    answering.held.set()
    answering.settled()
    assert answering.listed(ready_only="true") == {}
    assert answering.calls == 2


def test_closing_ends_what_is_still_being_asked(answering):
    answering.clock[0] = 400.0
    answering.held.clear()
    answering.listed()
    assert answering.asked.wait(30)
    (asking,) = answering.catalogue._asking.values()
    answering.held.set()
    answering.catalogue.close()
    assert not asking.is_alive()
    answering.clock[0] = 900.0
    answering.listed()
    assert answering.calls == 2


def test_what_the_manager_starts_or_stops_has_to_answer_anew():
    catalogue = TtsCatalogueService
    service = {
        "id": "audio_cpp",
        "adapter": "audio_cpp",
        "api_base": "http://127.0.0.1:1",
        "connection_mode": "managed_local",
        "manager_service": {"process": {"pid": 1}, "health": {"state": "healthy"}},
    }
    running = catalogue._health_observation_key(service, {})
    assert catalogue._native_discovery_key(service, {}) == running
    stopped = {**service, "manager_service": {"process": None, "health": None}}
    starting = {
        **service,
        "manager_service": {"process": {"pid": 2}, "health": {"state": "starting"}},
    }
    keys = {catalogue._health_observation_key(item, {}) for item in (service, stopped, starting)}
    assert len(keys) == 3


@pytest.mark.parametrize("first_view,second_view", [("full", "compact"), ("compact", "full")])
def test_admission_replay_projects_full_receipt_without_duplicate_run(
    app_case, first_view, second_view
):
    client, headers, services = app_case
    session_id = client.post(
        "/api/v1/sessions", json={"name": "Run view", "workflow_kind": "audiobook"}, headers=headers
    ).get_json()["id"]
    plan = client.post(
        f"/api/v1/sessions/{session_id}/generation-plan",
        json={"segments": [{"text": "Hello there."}]},
        headers=headers,
    )
    assert plan.status_code == 201
    url = f"/api/v1/sessions/{session_id}/generation-runs"
    mutation_headers = {**headers, "Idempotency-Key": "run-view:replay:1"}
    invalid = client.post(f"{url}?view=invalid", json={}, headers=mutation_headers)
    assert invalid.status_code == 422
    first = client.post(f"{url}?view={first_view}", json={}, headers=mutation_headers)
    assert first.status_code == 202, first.get_json()
    second = client.post(f"{url}?view={second_view}", json={}, headers=mutation_headers)
    assert second.status_code == 202, second.get_json()
    assert second.headers["Idempotency-Replayed"] == "true"
    full = first.get_json() if first_view == "full" else second.get_json()
    compact = first.get_json() if first_view == "compact" else second.get_json()
    # Only the long record of the settings is left out; what spoke is named instead.
    assert "settings_snapshot" in full
    assert compact.pop("speech_settings").keys() == {"service", "model", "voice"}
    assert compact == {key: value for key, value in full.items() if key != "settings_snapshot"}
    with services["database"].session() as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(GenerationRun)
                .where(GenerationRun.session_id == session_id)
            )
            == 1
        )
    full_list = client.get(url).get_json()["items"]
    compact_list = client.get(f"{url}?view=compact").get_json()["items"]
    limited_full = client.get(f"{url}?limit=25").get_json()["items"]
    limited_compact = client.get(f"{url}?view=compact&limit=25").get_json()["items"]
    assert all(item.pop("speech_settings")["service"] for item in [*compact_list, *limited_compact])
    assert compact_list == [
        {key: value for key, value in item.items() if key != "settings_snapshot"}
        for item in full_list
    ]
    assert limited_compact == [
        {key: value for key, value in item.items() if key != "settings_snapshot"}
        for item in limited_full
    ]
    assert client.get(f"{url}?view=invalid").status_code == 422


def test_mcp_run_compact_preserves_error_progress_selection_and_repair_fields():
    item = {
        "id": "run-1",
        "job_id": "job-1",
        "status": "failed",
        "error_message": "provider failure",
        "phase": "repairing_timing",
        "progress": 0.4,
        "queued_segment_ids": ["segment-1"],
        "source_generation_run_id": "source-1",
        "plan_revision_id": "plan-1",
        "result_generation_run_id": "repair-1",
        "timing_repair": {"status": "failed"},
        "settings_snapshot": {"tts": {"provider_configs": [{"id": "heavy"}]}},
    }
    application = Mock()
    application.list_generation_runs.return_value = {"items": [item]}
    runtime = SimpleNamespace(require_application=lambda: application)
    compact = list_generation_runs(runtime, ListGenerationRunsInput(session_id="session-1"))
    application.list_generation_runs.assert_called_once_with(
        "session-1", limit=20, include_repairs=False, view="compact"
    )
    assert compact["items"] == [
        {key: value for key, value in item.items() if key != "settings_snapshot"}
    ]
    full = list_generation_runs(
        runtime, ListGenerationRunsInput(session_id="session-1", view="full")
    )
    assert full["items"] == [item]


def test_preview_projection_retains_latest_file_and_catalog_cursor_semantics(app_case):
    _client, _headers, services = app_case
    catalogue = services["tts_catalogue"]
    now = datetime.now(timezone.utc)
    with services["database"].session() as session:
        workspace_id = initial_personal_workspace(session).id
        for index, voice in enumerate(("alloy", "alloy", "echo", "", "missing")):
            path = services["paths"].uploads / f"preview-{index}.wav"
            if voice != "missing":
                path.write_bytes(b"fixture")
            session.add(
                Artifact(
                    id=f"preview-{index}",
                    workspace_id=workspace_id,
                    kind="audio",
                    role="tts_voice_preview",
                    relative_path=str(path.relative_to(services["paths"].root)),
                    metadata_json={
                        "service_id": "openai",
                        "model": "tts-1",
                        "voice": voice,
                        "preview_text": f"Preview {index}",
                        "huge_unused": "x" * 20000,
                    },
                    updated_at=now + timedelta(seconds=index),
                )
            )
    loaded = []

    def record_load(artifact, _context):
        loaded.append(artifact.id)

    event.listen(Artifact, "load", record_load)
    try:
        previews = catalogue.previews()
    finally:
        event.remove(Artifact, "load", record_load)
    assert not loaded  # No whole ORM artifacts or metadata dictionaries loaded.
    assert [preview["artifact_id"] for preview in previews] == [
        "preview-2",
        "preview-1",
        "preview-0",
    ]
    assert all("huge_unused" not in preview for preview in previews)
    catalog = {
        "services": [{"id": "openai", "models": ["tts-1"], "voices": ["alloy", "echo"]}],
        "previews": previews,
    }
    entries = catalog_entries([], catalog, [])
    assert (
        next(item for item in entries if item["id"] == "alloy")["preview_artifact_id"]
        == "preview-1"
    )
    old_shape = deepcopy(catalog)
    old_shape["previews"] = [
        *previews,
        {"service_id": "openai", "model": "tts-1", "voice": "alloy", "artifact_id": "older"},
    ]
    assert entries == catalog_entries([], old_shape, [])
    page = query_catalog(entries, VoiceCatalogQuery(limit=1))
    other = query_catalog(
        catalog_entries([], old_shape, []), VoiceCatalogQuery(limit=1, cursor=page["next_cursor"])
    )
    assert other["catalog_revision"] == page["catalog_revision"]
    assert other["facets"] == page["facets"]


@pytest.mark.parametrize("warning", [False, True])
def test_discovery_failure_preserves_health_and_redacts_catalogue_error(
    app_case, monkeypatch, warning
):
    _client, _headers, services = app_case
    config = configure_old_native(services)
    config["provider_configs"][0]["api_key_env"] = "PANDRATOR_TEST_CATALOGUE_KEY"
    monkeypatch.setenv("PANDRATOR_TEST_CATALOGUE_KEY", "catalogue-secret-value")
    with services["database"].session() as session:
        workspace_id = initial_personal_workspace(session).id
        session.get(WorkspaceSetting, (workspace_id, "services.tts")).value_json = config
    catalogue = services["tts_catalogue"]
    health = Mock(return_value=TtsHealth(True, True))
    message = "catalogue-secret-value api_key=another-secret " + "x" * 600

    def enrich(service, *, api_key):
        assert service["id"] == "audio_cpp"
        assert api_key == "catalogue-secret-value"
        if warning:
            return {"voice_catalogue_warning": message}
        raise TtsProviderError("audio_cpp", "catalogue", message, retryable=True)

    discovery = Mock(side_effect=enrich)
    monkeypatch.setattr(catalogue.providers, "health", health)
    monkeypatch.setattr(catalogue.providers, "enrich_catalog", discovery)
    # Passive reads must not contact health or discovery.
    passive, _ = catalogue.snapshot(service_ids=["audio_cpp"], include_profiles=False)
    assert passive["services"][0]["catalogue"]["complete"] is False
    health.assert_not_called()
    discovery.assert_not_called()
    fresh, _ = catalogue.snapshot(refresh=True, service_ids=["audio_cpp"], include_profiles=False)
    row = fresh["services"][0]
    assert row["available"] is row["online"] is True
    assert not row["availability_reason"]
    assert row["health_checked_at"]
    assert row["catalogue"]["complete"] is False
    assert len(row["catalogue"]["error"]) <= 500
    assert "catalogue-secret-value" not in row["catalogue"]["error"]
    assert "another-secret" not in row["catalogue"]["error"]
    assert "catalogue-secret-value" not in str(row)
    assert "another-secret" not in str(row)
    assert health.call_count == discovery.call_count == 1


def test_optional_voice_discovery_warning_keeps_commercial_health_unknown(app_case, monkeypatch):
    _client, _headers, services = app_case
    config = configure_old_native(services)
    with services["database"].session() as session:
        workspace_id = initial_personal_workspace(session).id
        session.get(WorkspaceSetting, (workspace_id, "services.tts")).value_json = config
    catalogue = services["tts_catalogue"]
    monkeypatch.setattr(catalogue.providers, "health", Mock(return_value=TtsHealth(None, None)))
    monkeypatch.setattr(
        catalogue.providers,
        "enrich_catalog",
        Mock(return_value={"voice_catalogue_warning": "Some voices could not be listed."}),
    )

    fresh, _ = catalogue.snapshot(refresh=True, service_ids=["audio_cpp"], include_profiles=False)
    row = fresh["services"][0]
    assert row["online"] is None
    assert row["available"] is None
    assert not row["availability_reason"]
    assert row["voice_catalogue_warning"] == "Some voices could not be listed."
    assert row["catalogue"]["complete"] is False


@pytest.mark.parametrize(
    ("provenance", "available", "expected"),
    [
        (None, True, "unknown"),
        ({"complete": False, "error": None}, True, "unknown"),
        ({"complete": True, "error": "Discovery failed"}, True, "unknown"),
        ({"complete": True, "error": None}, True, "unknown"),
        (
            {
                "source": "runtime",
                "scope": "service",
                "service_id": "audio_cpp",
                "checked_at": "2026-10-15T00:00:00+00:00",
                "complete": True,
                "error": None,
            },
            True,
            "model_unavailable",
        ),
        (
            {
                "source": "cache",
                "scope": "service",
                "service_id": "audio_cpp",
                "checked_at": "2026-10-15T00:00:00+00:00",
                "complete": True,
                "error": None,
            },
            True,
            "model_unavailable",
        ),
        (
            {
                "source": "runtime",
                "scope": "model",
                "service_id": "audio_cpp",
                "checked_at": "2026-10-15T00:00:00+00:00",
                "complete": True,
                "error": None,
            },
            True,
            "unknown",
        ),
        (
            {
                "source": "runtime",
                "scope": "service",
                "service_id": "gemini",
                "checked_at": "2026-10-15T00:00:00+00:00",
                "complete": True,
                "error": None,
            },
            True,
            "unknown",
        ),
        ({"complete": False, "error": "Discovery failed"}, False, "unavailable"),
    ],
)
def test_managed_absent_model_requires_complete_discovery(provenance, available, expected):
    service = {
        "id": "audio_cpp",
        "models": ["listed"],
        "model_catalog": [{"id": "missing", "voice_mode": "cloning"}],
        "available": available,
        "catalogue": provenance,
    }
    voice = {
        "id": "voice",
        "name": "Voice",
        "revision": 1,
        "available_sample_count": 1,
        "metadata_json": {"providers": {"audio_cpp": {"status": "ready", "voice_id": "linked"}}},
    }
    entry = catalog_entries([voice], {"services": [service]}, [])[0]
    compatibility = next(item for item in entry["compatibility"] if item["model"] == "missing")
    assert compatibility["status"] == expected
    assert compatibility["catalogue"] == provenance


def test_scoped_mcp_configuration_reaches_backend_without_unrelated_discovery(
    app_case, monkeypatch
):
    from pandrator_mcp.clients.application_voices import ApplicationVoiceMethods
    from pandrator_mcp.schemas.e2e import ConfigureTtsInput
    from pandrator_mcp.tools.e2e import configure_tts

    client, headers, services = app_case
    configure_old_native(services, model=BREEZE, voices=("native",))
    catalogue = services["tts_catalogue"]
    requests = []
    created = client.post(
        "/api/v1/sessions",
        json={"name": "Scoped configuration", "workflow_kind": "audiobook"},
        headers=headers,
    )
    assert created.status_code == 201, created.get_json()
    session_id = created.get_json()["id"]

    class Application(ApplicationVoiceMethods):
        def _request_json(self, path, *, parameters=None, **kwargs):
            requests.append(parameters)
            response = client.get(path, query_string=parameters)
            assert response.status_code == 200, response.get_json()
            return response.get_json()

        def _request_binary_json(self, *args, **kwargs):
            raise AssertionError("Configuration must not request binary data")

        list_voices = Mock(return_value={"items": []})
        get_session_settings = Mock(return_value={"revision": 4, "override": {"speed": 0.9}})
        update_session_settings = Mock(return_value={"revision": 5})

    def health(service):
        assert service["id"] == "audio_cpp", "An unrelated provider was probed"
        return TtsHealth(True, True)

    def enrich(service, **kwargs):
        assert service["id"] == "audio_cpp", "An unrelated provider was discovered"
        return {
            "models": [BREEZE],
            "default_model": BREEZE,
            "model_catalog": [{"id": BREEZE, "voice_mode": "prebuilt"}],
            "model_voice_modes": {BREEZE: "prebuilt"},
            "voices": ["native"],
            "voice_catalogues": {BREEZE: ["native"]},
        }

    health_probe = Mock(side_effect=health)
    discover = Mock(side_effect=enrich)
    monkeypatch.setattr(catalogue.providers, "health", health_probe)
    monkeypatch.setattr(catalogue.providers, "enrich_catalog", discover)
    application = Application()
    runtime = SimpleNamespace(require_application=lambda: application)
    result = configure_tts(
        runtime,
        ConfigureTtsInput(
            session_id=session_id,
            service_id="AUDIO-CPP",
            model=BREEZE,
            expected_revision=4,
            idempotency_key="scoped-configuration",
        ),
    )
    assert requests == [{"session_id": session_id, "model": BREEZE}]
    assert health_probe.call_count == discover.call_count == 0
    assert result.result["selection"]["model"] == BREEZE
    saved = application.update_session_settings.call_args.kwargs
    assert saved["expected_revision"] == 4
    assert saved["idempotency_key"] == "scoped-configuration"
    assert saved["value"]["speed"] == 0.9
    assert saved["value"]["provider_switch_reviewed"] is True


def managed_audio_cpp(services, monkeypatch, installed, *, default):
    """A managed audio.cpp whose Manager reports these models on disk."""
    catalogue = services["tts_catalogue"]
    monkeypatch.setattr(catalogue.manager_bridge, "descriptor_path", "present")
    monkeypatch.setattr(
        catalogue.manager_bridge,
        "inventory",
        lambda: {
            "components": [
                {
                    "definition": {"id": "audio_cpp"},
                    "inspection": {"state": "present", "installed_model_ids": installed},
                }
            ],
            "services": [{"id": "tts.audio_cpp", "endpoint": "http://127.0.0.1:8060"}],
        },
    )
    with services["database"].session() as session:
        workspace_id = initial_personal_workspace(session).id
        session.add(
            WorkspaceSetting(
                workspace_id=workspace_id,
                key="services.tts",
                value_json={
                    "provider_configs": [
                        {
                            "id": "audio_cpp",
                            "adapter": "audio_cpp",
                            "connection_mode": "managed_local",
                            "default_model": default,
                            "models": [default],
                        }
                    ]
                },
                revision=1,
            )
        )
    return catalogue


INSTALLED = ["supertonic_3_orig", "higgs_audio_tts_4b_q8_0"]
MUSIC = "stable_audio_3_small_sfx_q8_0"


def configure_through_app(client, model):
    from pandrator_mcp.errors import PandratorMcpError
    from pandrator_mcp.schemas import ConfigureTtsInput
    from pandrator_mcp.tools.e2e import configure_tts

    class Accepted(Exception):
        """The model passed the check; the settings are read after it."""

    application = Mock()
    application.get_session_settings.side_effect = Accepted

    def tts_catalog(**kwargs):
        payload = client.get(f"/api/v1/services/tts/audio_cpp?model={kwargs['model']}").get_json()
        return {
            **{k: v for k, v in payload.items() if k != "service"},
            "services": [payload["service"]],
        }

    application.tts_catalog.side_effect = tts_catalog
    application.list_voices.return_value = {"items": []}
    runtime = SimpleNamespace(require_application=lambda: application)
    try:
        configure_tts(
            runtime,
            ConfigureTtsInput(
                session_id="session-1",
                service_id="audio_cpp",
                model=model,
                expected_revision=1,
                idempotency_key="installed-model-1",
            ),
        )
    except PandratorMcpError as error:
        return error
    except Accepted:
        return None
    raise AssertionError("the settings were never read")


def test_installed_models_are_known_without_a_refresh(app_case, monkeypatch):
    client, _headers, services = app_case
    catalogue = managed_audio_cpp(services, monkeypatch, [*INSTALLED, MUSIC], default=INSTALLED[0])
    monkeypatch.setattr(catalogue.providers, "enrich_catalog", Mock(side_effect=AssertionError))

    for view in ("full", "compact"):
        snapshot, _ = catalogue.snapshot(
            service_ids=["audio_cpp"], include_profiles=False, view=view
        )
        service = snapshot["services"][0]
        assert set(service["models"]) == set(INSTALLED)
        assert {row["id"] for row in service["model_catalog"]} >= set(INSTALLED)
        assert "_installed_model_ids" not in service
    assert configure_through_app(client, INSTALLED[1]) is None
    refused = configure_through_app(client, BREEZE)
    assert refused is not None and "not advertised" in str(refused)


def test_installed_models_decide_what_is_offered_after_a_refresh(app_case, monkeypatch):
    client, headers, services = app_case
    installed = [INSTALLED[0]]
    catalogue = managed_audio_cpp(services, monkeypatch, installed, default=INSTALLED[0])
    clock = [100.0]
    monkeypatch.setattr("pandrator.web.providers.tts_catalogue_service.monotonic", lambda: clock[0])
    monkeypatch.setattr(catalogue.providers, "health", lambda _service: TtsHealth(True, True))
    monkeypatch.setattr(
        tts_handler,
        "get_audio_cpp_model_catalog",
        Mock(
            return_value=[
                {"id": BREEZE, "task": "vdes", "loaded": False},
                {"id": INSTALLED[1], "task": "tts", "loaded": True},
            ]
        ),
    )
    monkeypatch.setattr(tts_handler, "get_audio_cpp_voice_catalog", lambda *_a, **_k: [])

    refreshed, _ = catalogue.snapshot(
        refresh=True, service_ids=["audio_cpp"], include_profiles=False
    )
    service = refreshed["services"][0]
    assert service["models"] == [INSTALLED[0]]
    assert BREEZE not in service["models"]

    kept, _ = catalogue.snapshot(service_ids=["audio_cpp"], include_profiles=False)
    kept_service = kept["services"][0]
    assert kept_service["models"] == [INSTALLED[0]]
    assert BREEZE not in kept_service["models"]

    installed.append(INSTALLED[1])
    full_service = catalogue.snapshot(service_ids=["audio_cpp"], include_profiles=False)[0][
        "services"
    ][0]
    live_row = next(item for item in full_service["model_catalog"] if item["id"] == INSTALLED[1])
    assert live_row.get("loaded") is True
    page = client.get(
        "/api/v1/services/tts",
        query_string={"view": "compact", "service_id": "audio_cpp"},
        headers=headers,
    ).get_json()
    page_service = next(item for item in page["services"] if item["id"] == "audio_cpp")
    assert set(page_service["models"]) == set(INSTALLED)
    assert BREEZE not in page_service["models"]
    assert configure_through_app(client, INSTALLED[1]) is None
    refused = configure_through_app(client, BREEZE)
    assert refused is not None and "not advertised" in str(refused)

    monkeypatch.setattr(
        tts_handler,
        "get_audio_cpp_model_catalog",
        Mock(return_value=[{"id": BREEZE, "task": "vdes", "loaded": False}]),
    )
    shorter, _ = catalogue.snapshot(refresh=True, service_ids=["audio_cpp"], include_profiles=False)
    assert set(shorter["services"][0]["models"]) == set(INSTALLED)
    assert BREEZE not in shorter["services"][0]["models"]

    clock[0] += 400.0
    assert configure_through_app(client, INSTALLED[1]) is None


def test_an_external_audio_cpp_ignores_the_manager_inventory(app_case, monkeypatch):
    _client, _headers, services = app_case
    catalogue = services["tts_catalogue"]
    configure_old_native(services)
    monkeypatch.setattr(
        catalogue.manager_bridge,
        "inventory",
        lambda: {
            "components": [
                {
                    "definition": {"id": "audio_cpp"},
                    "inspection": {"installed_model_ids": INSTALLED},
                }
            ],
            "services": [],
        },
    )
    snapshot, _ = catalogue.snapshot(service_ids=["audio_cpp"], include_profiles=False)
    assert snapshot["services"][0]["models"] == ["old_model"]
