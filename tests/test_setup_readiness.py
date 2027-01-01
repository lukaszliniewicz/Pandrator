"""Who can read, transcribe and answer as a language model: one answer for every page."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from pandrator.web.api import create_app
from pandrator.web.providers.readiness import (
    assess_transcription,
    language_model_readiness,
    speech_readiness,
    transcription_readiness,
)
from tests.web_test_support import prepare_web_test_data_root

NO_MANAGER = {"configured": False, "available": False}
MANAGER = {"configured": True, "available": True}


def managed(service_id="audio_cpp", **changes):
    return {
        "id": service_id,
        "name": service_id,
        "connection_mode": "managed_local",
        "manager_available": True,
        "manager_component_id": service_id,
        "manager_component_state": "present",
        "models": ["kokoro_82m_f16"],
        "online": None,
        **changes,
    }


def external(service_id, **changes):
    return {
        "id": service_id,
        "name": service_id.title(),
        "connection_mode": "external",
        "online": None,
        **changes,
    }


def paid(service_id, configured):
    return external(service_id, credential_required=True, credential_configured=configured)


def test_a_new_installation_has_nobody_to_read():
    services = [external("kokoro"), external("audio_cpp"), paid("openai", False)]
    assert speech_readiness(services, NO_MANAGER, frozenset()) == {"state": "missing", "by": []}


def test_a_key_a_model_or_an_own_server_each_answer_the_question():
    key = speech_readiness([paid("elevenlabs", True)], NO_MANAGER, frozenset())
    assert (key["state"], key["by"][0]["place"]) == ("ready", "account")

    model = speech_readiness([managed()], MANAGER, frozenset())
    assert (model["state"], model["by"][0]["place"]) == ("ready", "this_computer")

    server = speech_readiness([external("kokoro")], NO_MANAGER, frozenset({"kokoro"}))
    assert (server["state"], server["by"][0]["place"]) == ("ready", "server")
    # Switched off at the moment: it is still the one somebody chose.
    off = speech_readiness([external("kokoro", online=False)], NO_MANAGER, frozenset({"kokoro"}))
    assert off["state"] == "ready" and off["by"][0]["answering"] is False


def test_an_engine_without_a_model_does_not_read():
    empty = managed(models=[])
    assert speech_readiness([empty], MANAGER, frozenset())["state"] == "missing"
    absent = managed(manager_component_state="absent")
    assert speech_readiness([absent], MANAGER, frozenset())["state"] == "missing"


def test_a_manager_that_does_not_answer_is_no_reason_to_ask_who_reads():
    silent = managed(manager_available=False)
    assert speech_readiness([silent], MANAGER, frozenset())["state"] == "unknown"
    # Something else that is ready decides at once.
    both = speech_readiness([silent, paid("openai", True)], MANAGER, frozenset())
    assert both["state"] == "ready"


def test_speech_made_before_counts_when_its_service_was_never_saved():
    answer = speech_readiness([external("kokoro")], NO_MANAGER, frozenset(), has_spoken=True)
    assert answer == {"state": "ready", "by": []}


def engines(*available, **reasons):
    return {
        "stt": {
            "models": {
                name: {"available": name in available, "reason": reasons.get(name, "")}
                for name in ("whisper", "parakeet", "qwen3", "moss")
            }
        }
    }


AZURE = {
    "id": "azure_mai_transcribe_2_5",
    "label": "Azure",
    "credential_configured": True,
}


def test_nothing_installed_is_said_before_the_upload_and_a_connected_service_is_offered():
    alone = assess_transcription({"stt_engine": "auto"}, engines(), [])
    assert (alone["state"], alone["code"], alone["alternatives"]) == (
        "missing",
        "engine_missing",
        [],
    )

    connected = assess_transcription({"stt_engine": "auto"}, engines(), [AZURE])
    # Nobody's recording goes to a paid service without being asked.
    assert connected["code"] == "engine_missing"
    assert [item["id"] for item in connected["alternatives"]] == ["azure_mai_transcribe_2_5"]
    assert transcription_readiness(engines(), [AZURE])["state"] == "ready"


def test_a_cloud_service_needs_its_key_and_nothing_else():
    chosen = {"stt_engine": "azure_mai_transcribe_2_5"}
    assert assess_transcription(chosen, engines(), [AZURE])["state"] == "ready"
    without = assess_transcription(
        chosen, engines("whisper"), [{**AZURE, "credential_configured": False}]
    )
    assert without["code"] == "key_missing"
    assert [item["id"] for item in without["alternatives"]] == ["whisper"]


def test_an_engine_that_cannot_do_the_language_names_one_that_can():
    settings = {"stt_engine": "parakeet", "stt_language": "ja"}
    answer = assess_transcription(settings, engines("parakeet", "whisper"), [])
    assert answer["code"] == "language_unsupported"
    assert "Japanese" in answer["message"]
    assert "whisper" in [item["id"] for item in answer["alternatives"]]
    automatic = assess_transcription(
        {**settings, "stt_engine": "auto"}, engines("parakeet", "whisper"), []
    )
    assert automatic["state"] == "ready"


def test_word_times_decide_whether_qwen_can_do_persian():
    settings = {"stt_engine": "qwen3", "stt_language": "fa"}
    capabilities = engines("qwen3", "whisper")
    assert assess_transcription(settings, capabilities, [], word_times=False)["state"] == "ready"
    timed = assess_transcription(settings, capabilities, [], word_times=True)
    assert timed["code"] == "language_unsupported"
    assert "time of each word" in timed["message"]


def test_a_missing_model_is_downloaded_for_an_administrator_only(tmp_path):
    settings = {
        "stt_engine": "parakeet",
        "stt_language": "pl",
        "crispasr_cache_dir": str(tmp_path),
    }
    allowed = assess_transcription(settings, engines("parakeet"), [], may_download=True)
    assert (allowed["state"], allowed["download"]) == ("ready", True)
    refused = assess_transcription(settings, engines("parakeet"), [], may_download=False)
    assert refused["code"] == "model_needs_administrator"


def test_moss_alone_is_enough_where_the_speaker_model_may_not_be_fetched(monkeypatch):
    from pandrator.logic.dubbing import transcription_readiness

    def files(_settings, **_):
        return {
            "engine": "moss",
            "assets": [
                {"kind": "asr", "id": "moss", "status": "cached"},
                {"kind": "diarization", "id": "nemotron_diarization", "status": "will_download"},
            ],
        }

    monkeypatch.setattr(transcription_readiness, "diagnose_transcription_readiness", files)
    settings = {"stt_engine": "moss", "stt_language": "en", "moss_vad_enabled": True}
    administrator = assess_transcription(settings, engines("moss"), [], word_times=False)
    assert (administrator["state"], administrator["download"]) == ("ready", True)
    other = assess_transcription(
        settings, engines("moss"), [], word_times=False, may_download=False
    )
    assert (other["state"], other["download"]) == ("ready", False)


def test_only_what_can_start_is_offered_instead(tmp_path):
    settings = {"stt_engine": "parakeet", "crispasr_cache_dir": str(tmp_path)}
    both = engines("parakeet", "whisper")

    def offered(**who):
        answer = assess_transcription({**settings, "stt_language": "ja"}, both, [], **who)
        assert answer["code"] == "language_unsupported"
        return [item["id"] for item in answer["alternatives"]]

    assert offered(may_download=True) == ["whisper"]
    # Whisper's model is not here either, and this person may not fetch it.
    assert offered(may_download=False) == []


def test_every_file_a_run_would_fetch_counts(tmp_path, monkeypatch):
    from pandrator.logic.dubbing.transcription_readiness import diagnose_transcription_readiness

    settings = {
        "stt_engine": "whisper",
        "stt_model_quantization": "f16",
        "stt_language": "en",
        "crispasr_vad_enabled": True,
        "crispasr_vad_model": "silero",
        "crispasr_cache_dir": str(tmp_path),
    }
    # Not the files this computer happens to have.
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    (tmp_path / "ggml-large-v3.bin").write_bytes(b"model")
    allowed = assess_transcription(settings, engines("whisper"), [])
    assert (allowed["state"], allowed["download"]) == ("ready", True)
    refused = assess_transcription(settings, engines("whisper"), [], may_download=False)
    assert refused["code"] == "model_needs_administrator"

    # Plain text needs no times of words, and so no aligner.
    qwen = {**settings, "stt_engine": "qwen3", "stt_language": "en"}

    def aligner(word_times):
        found = diagnose_transcription_readiness(qwen, word_times=word_times)
        return next(item for item in found["assets"] if item["kind"] == "aligner")["status"]

    assert (aligner(True), aligner(False)) == ("missing", "not_required")


def test_an_own_language_model_server_needs_no_key():
    rows = [
        {"id": "1", "label": "Ollama", "own_server": True, "credential_configured": False},
        {"id": "2", "label": "OpenAI", "own_server": False, "credential_configured": False},
    ]
    assert [item["name"] for item in language_model_readiness(rows)["by"]] == ["Ollama"]


@pytest.fixture
def web(tmp_path):
    prepare_web_test_data_root(str(tmp_path))
    app = create_app(data_root=str(tmp_path), testing=True, background_maintenance=False)
    extension = app.extensions["pandrator"]
    _record, token = extension["auth"].create_api_token(
        "readiness fixture", scopes={"app.read", "app.write", "app.run"}
    )
    yield SimpleNamespace(
        app=app,
        extension=extension,
        client=app.test_client(),
        headers={"Authorization": f"Bearer {token}"},
    )
    extension["quick_transcriptions"].stop_maintenance()
    extension["database"].dispose()


def test_the_route_answers_for_an_empty_installation_and_only_for_readers(web, monkeypatch):
    monkeypatch.setattr(web.extension["services"].capabilities, "get", lambda **_options: engines())
    assert web.app.test_client().get("/api/v1/readiness").status_code == 401
    answer = web.client.get("/api/v1/readiness", headers=web.headers)
    assert answer.status_code == 200, answer.get_json()
    payload = answer.get_json()
    assert payload["speech"]["state"] == "missing"
    assert payload["transcription"]["state"] == "missing"
    assert payload["language_model"]["state"] == "missing"
    unknown = web.client.get("/api/v1/readiness?workspace_id=other", headers=web.headers)
    assert unknown.status_code == 404


def test_a_transcription_is_judged_without_a_project(web, monkeypatch):
    monkeypatch.setattr(
        web.extension["services"].capabilities, "get", lambda **_options: engines("whisper")
    )

    def ask(settings, **more):
        return web.client.post(
            "/api/v1/transcription-readiness",
            json={"settings": settings, **more},
            headers=web.headers,
        )

    answer = ask({"stt_engine": "moss"})
    assert answer.status_code == 200, answer.get_json()
    assert answer.get_json()["code"] == "engine_missing"
    assert ask({"crispasr_cache_dir": "/etc"}).status_code == 422
    assert ask({}, word_times="yes").status_code == 422
